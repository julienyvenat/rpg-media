from __future__ import annotations

import asyncio
import hmac
import os
from contextlib import asynccontextmanager
from typing import Literal
from time import perf_counter
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException
from mcp.server.transport_security import TransportSecuritySettings
from starlette.routing import Route

from rpg_media.mcp.server import create_mcp
from rpg_media.config import Settings
from rpg_media.core.auth import IdentityVerifier, read_principal
from rpg_media.core.jobs import JobError, JobQueue, Limits
from rpg_media.core.live_speech import LiveSpeech, LiveSpeechRequest
from rpg_media.core.session_recording import RecordingOpen, SegmentUpload, SessionRecordings, view as recording_view
from rpg_media.core.transcription import Transcription, TranscriptionRequest
from rpg_media.core.auth import generate_principal
from rpg_media.core.membership import HubMembership
from rpg_media.providers.images import ProviderError
from rpg_media.providers.registry import configured_providers, external_transcriber_from_env, local_cutout, local_wall_detector, session_transcriber_from_env, transcriber_from_env
from .ambiance import register_ambiance
from .library import register_library
from .media import asset_view, register_routes
from rpg_media.core.ambiance import AmbianceError, sound_presets_from_env
from .views import AssetView
from rpg_media.core.observability import CONTEXT, JOURNAL, LOGGER, STARTED_AT, UNJOURNALED, begin, configure_logging
from rpg_media.core.art_direction import CodexArtDirection
from rpg_media.core.game_activity import GameActivity
from rpg_media.core.sante import Health
from rpg_media.core.storage import AssetStore


def create_app(settings: Settings | None = None, *, providers=None, membership=None, limits=None, run_worker=True,
               transcriber=None, transcription_per_minute=None, external_transcriber=None,
               session_transcriber=None, art_directions=None) -> FastAPI:
    configure_logging()
    settings = settings or Settings.from_env()
    store = AssetStore(settings)
    queue=JobQueue(store,configured_providers() if providers is None else providers,
        membership=membership if membership is not None else HubMembership(
            os.environ.get('MEDIA_HUB_ORIGIN','https://hub.jdr.yvenat.eu'),os.environ.get('MEDIA_HUB_TOKEN_FILE'),
            secret_file=os.environ.get('MEDIA_HUB_SECRET_FILE'),development=settings.development),
        limits=limits if limits is not None else Limits.from_env(), game_activity=GameActivity.from_env(),
        art_directions=art_directions if art_directions is not None else CodexArtDirection.from_env(development=settings.development))
    recordings = queue.recordings = SessionRecordings(
        queue, session_transcriber_from_env() if session_transcriber is None else session_transcriber or None,
        settings.data_dir / "recordings")
    identity=IdentityVerifier(settings)
    mcp = create_mcp(queue,store,identity)
    allowed_hosts = ["localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*", "[::1]", "[::1]:*"]
    allowed_hosts.extend(h.strip() for h in os.environ.get("MEDIA_ALLOWED_HOSTS", "").split(",") if h.strip())
    mcp_app = mcp.streamable_http_app(json_response=True, stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=True, allowed_hosts=allowed_hosts,
            allowed_origins=["http://localhost:*", "http://127.0.0.1:*"]))

    @asynccontextmanager
    async def lifespan(app):
        try:
            async with mcp_app.router.lifespan_context(mcp_app):
                if run_worker:
                    await queue.start()
                    await recordings.start()
                yield
        finally:
            await recordings.stop()
            await queue.stop()
            if isinstance(queue.membership, HubMembership):
                await queue.membership.close()
            store.close()

    app = FastAPI(title="rpg-media", version="0.1.0", docs_url="/api/docs", redoc_url=None,
                  openapi_url="/api/openapi.json", lifespan=lifespan)
    app.state.mcp = mcp
    app.state.store = store
    app.state.identity = identity
    app.state.queue = queue
    app.state.wall_detector = local_wall_detector()
    app.state.cutout = local_cutout()
    # Page santé (lot 1) : `metrics` et journaux seulement pour le collecteur, qui présente ce jeton.
    sante_token = os.environ.get("RPG_SANTE_TOKEN", "")
    version = os.environ.get("RPG_VERSION") or None
    health = app.state.health = Health(store, queue.providers)

    def error(request, status, headers=None, reason=None):
        codes = {400:'bad_request',401:"unauthorized", 403:"forbidden", 404:"not_found",409:'conflict',413:'payload_too_large',
                 422:"validation_error",429:'rate_limited',500:"internal_error",503:'service_unavailable'}
        return JSONResponse({"error":{"code":codes.get(status,"bad_request"), "message":"Request failed", "details":[{'code':reason}] if reason else []},
                             "request_id":request.state.request_id}, status_code=status, headers=headers)

    @app.middleware("http")
    async def request_log(request, call_next):
        try:
            request_id = str(UUID(request.headers.get("X-Request-ID", "")))
        except ValueError:
            request_id = str(uuid4())
        request.state.request_id = request_id
        context_token = begin(request_id)
        quiet_token = UNJOURNALED.set(request.url.path.startswith("/healthz"))
        start = perf_counter()
        try:
            try:
                response = await call_next(request)
            except Exception:
                response = error(request, 500)
            response.headers["X-Request-ID"] = request_id
            if request.url.path.startswith(("/api/v1/", "/mcp")):
                response.headers["Cache-Control"] = "no-store"
            LOGGER.info("HTTP request completed", extra={"event":"http_request", "request_id":request_id,
                        "method":request.method, "route":getattr(request.scope.get("route"),"path","unmatched"),
                        "status":response.status_code, "duration_ms":round((perf_counter()-start)*1000,3)})
        finally:
            UNJOURNALED.reset(quiet_token)
            CONTEXT.reset(context_token)
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request, exc):
        return error(request, exc.status_code, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return error(request, 422)

    @app.exception_handler(JobError)
    @app.exception_handler(ProviderError)
    async def generation_error(request, exc):
        code=exc.code
        if code=='forbidden':
            status=403
        elif code in ('hub_unavailable','provider_unavailable','provider_busy','provider_outdated','provider_failed','personal_models_disabled',
                    'cutout_unavailable','cutout_outdated','cutout_failed','transcription_saturated','transcription_unavailable',
                    'external_key_missing','external_cap_reached','external_unavailable'):
            status=503
        elif code in ('audio_too_large','recording_too_long'):
            status=413
        elif code=='recording_not_found':
            status=404
        elif code=='recording_closed':
            status=409
        elif code=='cutout_invalid':
            status=502
        elif code in ('user_quota_exceeded','campaign_quota_exceeded','daily_quota_exhausted','transcription_quota_exceeded','budget_exceeded','personal_budget_exceeded','personal_budget_reserved'):
            status=429
        else:
            status=422
        return error(request,status,reason=code)

    @app.exception_handler(AmbianceError)
    async def ambiance_error(request, exc):
        return error(request, 404 if exc.code == 'scene_not_found' else 409 if exc.code in ('scene_exists','too_many_scenes') else 422,
                     reason=exc.code)

    def sante(request: Request) -> bool:
        given = request.headers.get("X-Sante-Token", "")
        return bool(sante_token) and hmac.compare_digest(given.encode(), sante_token.encode())

    def require_sante(request: Request):
        if not sante(request):
            raise HTTPException(404)

    @app.get("/healthz", include_in_schema=False)
    async def healthz(request: Request):
        dependencies = await health.dependencies()
        body = {"status": "ok" if all(d["status"] == "ok" for d in dependencies.values()) else "degraded",
                "service": "rpg-media", "version": version, "started_at": STARTED_AT, "dependencies": dependencies}
        if sante(request):
            body["metrics"] = await health.metrics()
        return body

    # Le jeton est vérifié avant les paramètres : sans lui, la route répond 404 quoi qu'on envoie.
    @app.get("/healthz/journaux", include_in_schema=False, dependencies=[Depends(require_sante)])
    async def journaux(after: int = Query(0, ge=0), limit: int = Query(1000, ge=1, le=5000)):
        # Corps déjà sérialisé : ni modèle de réponse ni jsonable_encoder.
        return Response(content=await asyncio.to_thread(JOURNAL.read, after, limit), media_type="application/json")

    async def asset_for(ident, principal):
        return await queue.visibility.get(ident, principal)

    @app.get("/api/v1/assets/{ident}",response_model=AssetView)
    async def asset_metadata(ident: UUID, response:Response, lang:Literal['en','fr']='en', principal: dict = Depends(read_principal)):
        asset = await asset_for(str(ident), principal)
        response.headers['Cache-Control']='no-store'
        return asset_view(asset,lang,principal)

    @app.get("/api/v1/assets/{ident}/file")
    async def asset_file(ident: UUID, request: Request, principal: dict = Depends(read_principal)):
        asset = await asset_for(str(ident), principal)
        path = store.blob_path(asset)
        if not path.is_file():
            raise HTTPException(404)
        etag = '"'+asset.content_sha256+'"'
        headers = {"ETag":etag, "Cache-Control":"no-store", "Vary":"Authorization",
                   "X-Content-Type-Options":"nosniff"}
        candidates = request.headers.get("If-None-Match", "").split(",")
        if any(value.strip().removeprefix("W/") in (etag,"*") for value in candidates):
            return Response(status_code=304, headers=headers)
        return FileResponse(path, media_type=asset.mime, headers=headers)

    live = LiveSpeech(queue)
    app.state.live_speech = live

    @app.post("/api/v1/speech/live", responses={200: {"content": {"audio/wav": {}, "audio/mpeg": {}}}})
    async def live_speech(body: LiveSpeechRequest, principal: dict = Depends(generate_principal)):
        result = await live.synthesize(body, principal)
        return Response(result.content, media_type=result.mime, headers={"Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff", "X-Speech-Provider": result.provider})

    transcription = app.state.transcription = Transcription(
        queue, transcriber_from_env() if transcriber is None else transcriber, per_minute=transcription_per_minute,
        external=external_transcriber_from_env() if external_transcriber is None else external_transcriber)

    @app.post("/api/v1/transcriptions")
    async def transcribe(body: TranscriptionRequest, principal: dict = Depends(generate_principal)):
        result = await transcription.transcribe(body, principal)
        return JSONResponse({"text": result.text, "lang": body.lang, "provider": result.provider, "model": result.model,
                             "external": result.external}, headers={"Cache-Control": "no-store"})

    # Transcription de la séance après coup (lot 5, SV-12 à SV-15) : docs/session-transcription.md.
    @app.post("/api/v1/session-recordings", status_code=201)
    async def open_recording(body: RecordingOpen, response: Response, principal: dict = Depends(generate_principal)):
        found, created = await recordings.open(body, principal)
        if not created:
            response.status_code = 200
        return recording_view(found)

    @app.post("/api/v1/session-recordings/{ident}/segments", status_code=204)
    async def add_segment(ident: UUID, body: SegmentUpload, principal: dict = Depends(generate_principal)):
        await recordings.add(ident, body, principal)
        return Response(status_code=204)

    @app.post("/api/v1/session-recordings/{ident}/close")
    async def close_recording(ident: UUID, principal: dict = Depends(generate_principal)):
        return recording_view(await recordings.close(ident, principal))

    @app.delete("/api/v1/session-recordings/{ident}", status_code=204)
    async def delete_recording(ident: UUID, principal: dict = Depends(generate_principal)):
        await recordings.delete(ident, principal)
        return Response(status_code=204)

    @app.get("/api/v1/session-recordings")
    async def list_recordings(campaign_ref: str = Query(pattern=r"^campaign/[A-Za-z0-9_-]{1,191}$"),
                              principal: dict = Depends(read_principal)):
        return {"items": [recording_view(found) for found in await recordings.listing(campaign_ref, principal)]}

    @app.get("/api/v1/session-recordings/{ident}")
    async def get_recording(ident: UUID, principal: dict = Depends(read_principal)):
        return recording_view(await recordings.owned(ident, principal, write=False), transcript=True)

    register_routes(app,queue,store)
    register_ambiance(app,queue,sound_presets_from_env(os.environ))
    register_library(app, os.environ.get("MEDIA_LIBRARY_MANIFEST"),
                     os.environ.get("MEDIA_LIBRARY_DIR", str(settings.data_dir / "library")))
    app.router.routes.append(Route("/mcp", endpoint=mcp_app, methods=["GET", "POST", "DELETE"]))
    return app
