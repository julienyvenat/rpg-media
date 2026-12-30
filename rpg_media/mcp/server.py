from __future__ import annotations

from contextlib import asynccontextmanager
import json
import os
from time import perf_counter
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, TextContent
from pydantic import Field, ValidationError
from rpg_kit.identity import require_scope
from rpg_kit.secrets import read_token_file

from rpg_media.api.media import ImageGeneration, MusicGeneration, SoundGeneration, SpeechGeneration, asset_view, job_view, styles_view
from rpg_media.core.jobs import CampaignPolicyPatch, JobError
from rpg_media.core.personal import PersonalInput
from rpg_media.core.session_recording import view as recording_view
from rpg_media.core.visibility import VisibilityChange
from rpg_media.core.observability import CONTEXT, LOGGER, begin, current_request_id
from rpg_media.providers.images import ProviderError

TOOLS={'set_asset_visibility','service_info','generate_image','generate_speech','generate_sound','generate_music','get_job','get_asset','list_styles','get_campaign_media_policy','update_campaign_media_policy','list_personal_models','create_personal_model','update_personal_model','delete_personal_model','get_session_transcript'}


async def normalize_tool_errors(ctx,call_next):
    result=await call_next(ctx)
    parsed=CallToolResult.model_validate(result) if ctx.method=='tools/call' and isinstance(result,dict) else result
    if ctx.method=='tools/call' and isinstance(parsed,CallToolResult) and parsed.is_error and parsed.structured_content is None:
        # SDK argument validation happens before the tool body.
        name=(ctx.params or {}).get('name')
        request=ctx.request
        ident=current_request_id() or (getattr(request.state,'request_id',None) if request is not None else None)
        ident=ident or str(uuid4())
        code='validation_error' if name in TOOLS else 'not_found'
        payload={'error':{'code':code,'message':'Request failed','details':[]},'request_id':ident}
        LOGGER.info('MCP invocation completed',extra={'event':'mcp_tool','request_id':ident,
                    'tool':name if name in TOOLS else 'unknown','status':code,'duration_ms':0})
        return CallToolResult(content=[TextContent(text=json.dumps(payload))],structuredContent=payload,isError=True)
    return result


def create_mcp(queue=None, store=None, identity=None, *, transport='http') -> MCPServer:
    @asynccontextmanager
    async def lifespan(server):
        try:
            if transport=='stdio' and queue is not None:
                await queue.start()
            yield {}
        finally:
            if transport=='stdio' and queue is not None:
                await queue.stop()
                store.close()

    server = MCPServer('rpg-media', instructions='Générer uniquement quand le MJ a besoin d’un média. Images et voix approuvées gratuites, disponibilité et délai best effort, aucun repli payant ; coûts inconnus refusés. Les fournisseurs fake produisent des fixtures, pas une narration.',lifespan=lifespan,middleware=[normalize_tool_errors])

    def http_request(ctx):
        try:
            return ctx.request_context.request
        except (ValueError,LookupError):
            return None

    def principal(ctx,scope):
        try:
            if transport=='stdio':
                token=read_token_file(os.environ.get('RPG_TOKEN_FILE'))
            else:
                request=http_request(ctx)
                if request is None:
                    raise HTTPException(401)
                scheme,_,token=request.headers.get('Authorization','').partition(' ')
                if scheme.lower()!='bearer' or not token:
                    raise HTTPException(401)
            value=identity.verify(token)
        except Exception:
            raise HTTPException(401) from None
        try:
            require_scope(value,scope)
            if value.get("sub")=="service/table" and scope=="media:generate": raise HTTPException(403)
        except PermissionError:
            raise HTTPException(403) from None
        return value

    async def invoke(ctx,tool,operation):
        request=http_request(ctx)
        request_id=current_request_id()
        # stdio (or a context not carried into the SDK task): each tool invocation opens its own action context.
        context_token=None if request_id else begin(request_id:=getattr(getattr(request,'state',None),'request_id',None) or str(uuid4()))
        started=perf_counter()
        code='ok'
        try:
            result=await operation()
            return CallToolResult(content=[TextContent(text=json.dumps(result,ensure_ascii=False))],structuredContent=result,isError=False)
        except Exception as exc:
            details=[]
            if isinstance(exc,HTTPException):
                code={401:'unauthorized',403:'forbidden',404:'not_found',409:'conflict',503:'service_unavailable'}.get(exc.status_code,'validation_error')
            elif isinstance(exc,(JobError,ProviderError)):
                reason=exc.code
                code=('forbidden' if reason=='forbidden' else 'service_unavailable' if reason in ('hub_unavailable','provider_unavailable','personal_models_disabled')
                      else 'rate_limited' if reason in ('budget_exceeded','user_quota_exceeded','daily_quota_exhausted','campaign_quota_exceeded','personal_budget_exceeded','personal_budget_reserved') else 'validation_error')
                details=[{'code':reason}]
            else:
                code='validation_error' if isinstance(exc,(ValidationError,ValueError)) else 'internal_error'
            payload={'error':{'code':code,'message':'Request failed','details':details},'request_id':request_id}
            return CallToolResult(content=[TextContent(text=json.dumps(payload))],structuredContent=payload,isError=True)
        finally:
            LOGGER.info('MCP invocation completed',extra={'event':'mcp_tool','request_id':request_id,'tool':tool,
                        'status':code,'duration_ms':round((perf_counter()-started)*1000,3)})
            if context_token is not None:
                CONTEXT.reset(context_token)

    @server.tool(description='Vérifier le service et sa version ; outil public, aucun média privé.')
    async def service_info(ctx:Context) -> CallToolResult:
        async def operation():
            return {'service':'rpg-media','version':'0.1.0'}
        return await invoke(ctx,'service_info',operation)

    @server.tool(description='Demander portrait/scène/battlemap/couverture quand le MJ le juge utile. body identique au POST REST images ; défaut campagne puis opérateur, modèles approuvés OpenRouter ; personal_model_id sélectionne explicitement votre compte fournisseur. Retourne un job avec fournisseur et estimation EUR ; coût inconnu refusé, disponibilité best effort. fake-image est une fixture.')
    async def generate_image(body:ImageGeneration,ctx:Context) -> CallToolResult:
        async def operation():
            job=await queue.submit(body,principal(ctx,'media:generate'))
            return job_view(job,queue)
        return await invoke(ctx,'generate_image',operation)

    @server.tool(description='Narration ou dialogue PNJ FR/EN, body identique au POST REST speech ; défaut openrouter-speech et MP3. Segmentation et budget réservés avant appel ; coût personnel comptabilisé sur reçus USD, sinon gratuit. fake-speech produit une tonalité WAV, pas une voix parlée. Voix de PNJ (WAV) : voice_design (conception) ou reference_asset_id + reference_text (clonage, emotion fear/anger/threat pour une réplique fétiche), seed pour une autre candidate ; provider default → GPU local, repli voix générique (docs/local-gpu.md). Retourne un job, aucun base64.')
    async def generate_speech(body:SpeechGeneration,ctx:Context) -> CallToolResult:
        async def operation():
            job=await queue.submit(body,principal(ctx,'media:generate'))
            return job_view(job,queue)
        return await invoke(ctx,'generate_speech',operation)

    @server.tool(description='Ambiance ou musique de scène, ou cri de créature (sound.category = cry, son court), cherché dans les banques de sons (catalogue de l’opérateur, puis Freesound), body identique au POST REST sounds ; jamais généré. L’asset garde source, licence et attribution. Sans résultat : job en échec sound_not_found. fake-sound-bank est une fixture.')
    async def generate_sound(body:SoundGeneration,ctx:Context) -> CallToolResult:
        async def operation():
            job=await queue.submit(body,principal(ctx,'media:generate'))
            return job_view(job,queue)
        return await invoke(ctx,'generate_sound',operation)

    @server.tool(description='Musique de scène générée sur le PC de calcul local (ACE-Step 1.5), quand les banques de sons n’ont rien qui colle : préparation seulement (service media:prepare, universe_ref), instrumental, boucle de 2 min à 2 min 40 sans coupure (ou, avec music.song, une chanson chantée en FR ou en EN, jamais sans paroles validées par le créateur : approval.lyrics_sha256 = sha256 des paroles, sinon lyrics_not_approved), 2 ou 3 versions (music.versions) à faire écouter au créateur ; seed pour une autre version. Dernière priorité de la file, jamais pendant une partie : le job attend la fin de la partie. PC absent : provider_unavailable ; boucle impossible : loop_not_found ; la bibliothèque libre reste la source. fake-music est une fixture.')
    async def generate_music(body:MusicGeneration,ctx:Context) -> CallToolResult:
        async def operation():
            job=await queue.submit(body,principal(ctx,'media:generate'))
            return job_view(job,queue)
        return await invoke(ctx,'generate_music',operation)

    @server.tool(description='Lire un job par UUID, attendre au plus 30 secondes. Propriétaire ou MJ seulement ; audio complet en segments ordonnés, jamais publication partielle.')
    async def get_job(ident:UUID,ctx:Context,wait_seconds:Annotated[int,Field(ge=0,le=30)]=0) -> CallToolResult:
        async def operation():
            job=await queue.wait(str(ident),principal(ctx,'media:read'),wait_seconds)
            if job is None:
                raise HTTPException(404)
            return job_view(job,queue)
        return await invoke(ctx,'get_job',operation)

    @server.tool(description='Annuler un job anticipé (priority anticipated) devenu improbable, tant qu’il attend en file : demandeur seulement, réservation rendue ; un job déjà en cours ou fait est rendu tel quel.')
    async def cancel_job(ident:UUID,ctx:Context) -> CallToolResult:
        async def operation():
            job=await queue.cancel(str(ident),principal(ctx,'media:generate'))
            if job is None:
                raise HTTPException(404)
            return job_view(job,queue)
        return await invoke(ctx,'cancel_job',operation)

    @server.tool(description='Lire les métadonnées et URL privée d’un asset par UUID ; mêmes droits/provenance que REST. Aucun prompt secret ou contenu base64. Le fichier exige son propre Bearer.')
    async def get_asset(ident:UUID,ctx:Context,lang:Literal['en','fr']='en') -> CallToolResult:
        async def operation():
            actor=principal(ctx,'media:read')
            asset=await queue.visibility.get(str(ident),actor)
            return asset_view(asset,lang,actor)
        return await invoke(ctx,'get_asset',operation)

    @server.tool(description='Révéler ou révoquer un asset dans sa campagne : MJ actuel uniquement, version et opération idempotente, mêmes droits que REST.')
    async def set_asset_visibility(ident:UUID,body:VisibilityChange,ctx:Context) -> CallToolResult:
        async def operation():
            return await queue.visibility.change(str(ident),body,principal(ctx,'media:generate'))
        return await invoke(ctx,'set_asset_visibility',operation)

    @server.tool(description='Choisir un style et un format d’image avant génération, par univers/type, FR/EN. Catalogue identique à REST ; noms, versions et dimensions, sans template secret. Le style ne garantit ni disponibilité ni coût.')
    async def list_styles(ctx:Context,universe_ref:Annotated[str|None,Field(max_length=300)]=None,
                          type:Literal['portrait','scene','battlemap','cover','map','item']|None=None,lang:Literal['en','fr']='en',
                          limit:Annotated[int,Field(ge=1,le=200)]=50,offset:Annotated[int,Field(ge=0)]=0) -> CallToolResult:
        async def operation():
            principal(ctx,'media:read')
            return styles_view(queue,universe_ref,type,lang,limit,offset)
        return await invoke(ctx,'list_styles',operation)

    @server.tool(description='Lire les modèles image par défaut et le responsable d’une campagne ; appartenance actuelle vérifiée au hub. Gratuité seulement best effort.')
    async def get_campaign_media_policy(campaign_ref:Annotated[str,Field(pattern=r"^campaign/[a-zA-Z0-9_-]+$",max_length=200)],ctx:Context) -> CallToolResult:
        async def operation():
            return await queue.get_policy(campaign_ref,principal(ctx,'media:read'))
        return await invoke(ctx,'get_campaign_media_policy',operation)

    @server.tool(description='Modifier le défaut image approuvé et gratuit : MJ courant ou joueur responsable. Seul le MJ humain peut désigner un joueur membre actuel ; null rétablit le défaut opérateur.')
    async def update_campaign_media_policy(campaign_ref:Annotated[str,Field(pattern=r"^campaign/[a-zA-Z0-9_-]+$",max_length=200)],body:CampaignPolicyPatch,ctx:Context) -> CallToolResult:
        async def operation():
            return await queue.patch_policy(campaign_ref,body,principal(ctx,'media:generate'))
        return await invoke(ctx,'update_campaign_media_policy',operation)

    @server.tool(description='Transcription d’une séance après coup (saisie vocale, lot 5) : texte horodaté avec qui parle, pour le MJ de la campagne seul (humain, table ou MJ IA). Statut recording/pending/running/done/failed ; transcript nul tant qu’elle n’est pas faite. Jamais d’audio.')
    async def get_session_transcript(campaign_ref:Annotated[str,Field(pattern=r"^campaign/[a-zA-Z0-9_-]+$",max_length=200)],
                                     session_ref:Annotated[str,Field(pattern=r"^[A-Za-z0-9_:/.-]{1,200}$")],ctx:Context) -> CallToolResult:
        async def operation():
            recordings=getattr(queue,'recordings',None)
            found=None if recordings is None else next((item for item in await recordings.listing(campaign_ref,principal(ctx,'media:read'))
                                                       if item.session_ref==session_ref),None)
            if found is None:
                raise HTTPException(404)
            return recording_view(found,transcript=True)
        return await invoke(ctx,'get_session_transcript',operation)

    @server.tool(description='Lister uniquement vos associations OpenRouter personnelles, sans clé. Le fournisseur facture votre compte ; choix explicite à chaque génération.')
    async def list_personal_models(ctx:Context) -> CallToolResult:
        async def operation():
            return await queue.list_personal(principal(ctx,'media:read'))
        return await invoke(ctx,'list_personal_models',operation)

    @server.tool(description='Associer votre clé OpenRouter avec limite native positive et budget USD explicite. Clé chiffrée ; aucun usage automatique ou partage MJ.')
    async def create_personal_model(body:PersonalInput,ctx:Context) -> CallToolResult:
        async def operation():
            return await queue.save_personal(body,principal(ctx,'media:generate'))
        return await invoke(ctx,'create_personal_model',operation)

    @server.tool(description='Remplacer votre association et renouveler sa clé ; les jobs de version précédente sont révoqués.')
    async def update_personal_model(ident:UUID,body:PersonalInput,ctx:Context) -> CallToolResult:
        async def operation():
            return await queue.save_personal(body,principal(ctx,'media:generate'),str(ident))
        return await invoke(ctx,'update_personal_model',operation)

    @server.tool(description='Désactiver votre association personnelle et effacer sa clé chiffrée ; aucune suppression des dépenses comptabilisées.')
    async def delete_personal_model(ident:UUID,ctx:Context) -> CallToolResult:
        async def operation():
            return await queue.delete_personal(str(ident),principal(ctx,'media:generate'))
        return await invoke(ctx,'delete_personal_model',operation)

    return server
