"""Transcription de la séance après coup (CDC Saisie vocale avec Whisper, lot 5, SV-12 à SV-15) : enregistrement relayé
par la table, transcription de nuit avec qui parle, audio effacé, texte lisible du MJ seul."""
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import sqlite3

import httpx
import pytest
from sqlmodel import Session

from rpg_media.core.models import SessionRecording
from rpg_media.providers.transcription import FakeTranscriber, LocalSessionTranscriber
from .test_storage import headers, settings  # noqa: F401 (fixture)
from .test_transcription import MARKER, Transcribing, media, speech, table, create_worker  # noqa: F401 (fixture)

NOW = datetime.now(timezone.utc) - timedelta(minutes=5)


class SessionBackend(Transcribing):
    def transcribe_segments(self, samples, lang, vocabulary):
        self.work("transcribe-session", lang, tuple(vocabulary))
        return [{"start": 0.5, "text": "Je pousse la porte du phare."}, {"start": 4.0, "text": "  "},
                {"start": 6.25, "text": f"Je parle à {vocabulary[0] if vocabulary else 'personne'}."}]


class Free:
    def __init__(self, free=True):
        self.value = free

    async def free(self):
        return self.value


@pytest.fixture
def recorder(media):
    build, key, _ = media
    backend = SessionBackend()

    def make(session_transcriber=None, free=True):
        if session_transcriber is None:
            session_transcriber = LocalSessionTranscriber(
                url="http://gpu:8090", transport=httpx.ASGITransport(app=create_worker(backend)))
        client = build(session_transcriber=session_transcriber)
        client.app.state.recordings = recordings = client.app.state.transcription.queue.recordings
        recordings.queue.game_activity = Free(free)
        if isinstance(session_transcriber, LocalSessionTranscriber):
            async def available():
                return True
            session_transcriber.available = available
        return client, recordings

    return make, key, backend


def opening(**changes):
    return {"campaign_ref": "campaign/alpha", "session_ref": "hub:session/s1", "lang": "fr",
            "vocabulary": [" Brann ", "Brann", "Ysolde"], **changes}


def segment(sub="user/alice", speaker="Alice (Ysolde)", at=NOW, audio=None):
    return {"speaker_sub": sub, "speaker": speaker, "started_at": at.isoformat(),
            "audio": base64.b64encode(speech() if audio is None else audio).decode()}


def gm(key):
    return headers(key, sub="user/gm", role="gm", scope="media:read")


def record(client, key, segments=((("user/alice", "Alice (Ysolde)", NOW + timedelta(seconds=30))),
                                  ("user/gm", "Salon", NOW))):
    opened = client.post("/api/v1/session-recordings", json=opening(), headers=table(key))
    assert opened.status_code == 201, opened.text
    ident = opened.json()["recording_id"]
    recordings = client.app.state.recordings
    with Session(recordings.engine) as session:  # ouverte avant le premier morceau
        found = session.get(SessionRecording, "recording/" + ident)
        found.created_at = NOW - timedelta(minutes=1)
        session.add(found)
        session.commit()
    for sub, speaker, at in segments:
        response = client.post(f"/api/v1/session-recordings/{ident}/segments", json=segment(sub, speaker, at),
                               headers=table(key))
        assert response.status_code == 204, response.text
    return ident


def run(recordings):
    return asyncio.run(recordings.run_one())


def audio_left(settings):
    folder = settings.data_dir / "recordings"
    return [path for path in folder.rglob("*") if path.is_file()]


def test_closed_session_is_transcribed_at_night_with_who_speaks_and_its_audio_erased(recorder, settings):
    make, key, backend = recorder
    client, recordings = make()
    with client:
        ident = record(client, key)
        assert len(audio_left(settings)) == 2  # SV-12 : le serveur enregistre
        assert run(recordings) is False  # pas encore fermée : rien ne part
        closed = client.post(f"/api/v1/session-recordings/{ident}/close", headers=table(key))
        assert closed.status_code == 200 and closed.json()["status"] == "pending"
        assert run(recordings) is True
        body = client.get(f"/api/v1/session-recordings/{ident}", headers=gm(key)).json()
    assert body["status"] == "done" and body["transcribed_at"]
    lines = body["transcript"]["lines"]
    # SV-12 : qui parle, d'après le micro ; dans l'ordre de la séance, toutes voix mêlées ; lignes vides ignorées.
    assert [(line["speaker"], line["text"]) for line in lines] == [
        ("Salon", "Je pousse la porte du phare."), ("Salon", "Je parle à Brann."),
        ("Alice (Ysolde)", "Je pousse la porte du phare."), ("Alice (Ysolde)", "Je parle à Brann.")]
    assert lines[1]["at"] == (NOW + timedelta(seconds=6.25)).isoformat()
    assert body["transcript"]["model"] == "fake-whisper" and body["transcript"]["provider"] == "local-whisper"
    assert backend.calls == [("transcribe-session", "fr", ("Brann", "Ysolde"))] * 2
    # SV-14 : plus un octet d'audio, ni sur le disque ni dans la base.
    assert audio_left(settings) == []
    database = settings.database_url.removeprefix("sqlite:///")
    for path in [database, *(p for p in settings.data_dir.rglob("*") if p.is_file())]:
        assert MARKER not in open(path, "rb").read(), path
    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT count(*) FROM recordingsegment").fetchone() == (0,)


def test_nothing_is_transcribed_during_a_game_or_before_waiting_jobs(recorder, settings, monkeypatch):
    """SV-15 : après le direct et toute autre demande, la nuit ; l'audio attend sans échouer."""
    make, key, backend = recorder
    client, recordings = make(free=False)
    with client:
        ident = record(client, key)
        client.post(f"/api/v1/session-recordings/{ident}/close", headers=table(key))
        assert run(recordings) is False
        assert recordings.find(ident).status == "pending" and len(audio_left(settings)) == 2
        recordings.queue.game_activity.value, recordings.hold = True, 0.0
        monkeypatch.setattr(recordings.queue, "foreground_waiting", lambda: True)
        assert run(recordings) is False and backend.calls == []
        monkeypatch.setattr(recordings.queue, "foreground_waiting", lambda: False)
        assert run(recordings) is False  # on attend une minute avant de relire
        recordings.hold = 0.0
        assert run(recordings) is True and recordings.find(ident).status == "done"


def test_pc_away_keeps_the_audio_for_later(recorder, settings):
    make, key, _ = recorder
    away = LocalSessionTranscriber(url="http://gpu:8090", transport=httpx.MockTransport(lambda request: httpx.Response(404)))
    client, recordings = make(session_transcriber=away)
    with client:
        ident = record(client, key)
        client.post(f"/api/v1/session-recordings/{ident}/close", headers=table(key))
        assert run(recordings) is False
    assert recordings.find(ident).status == "pending" and len(audio_left(settings)) == 2


def test_transcript_is_for_the_gm_only(recorder):
    """SV-14 : texte rattaché à la campagne, invisible des joueurs."""
    make, key, _ = recorder
    client, recordings = make(session_transcriber=FakeTranscriber())
    with client:
        ident = record(client, key)
        client.post(f"/api/v1/session-recordings/{ident}/close", headers=table(key))
        assert run(recordings) is True
        path = f"/api/v1/session-recordings/{ident}"
        listing = "/api/v1/session-recordings?campaign_ref=campaign/alpha"
        for auth in (headers(key, sub="user/alice", role="player", scope="media:read"),
                     headers(key, sub="user/gm", role="gm", scope="media:generate"),
                     headers(key, sub="user/gm", role="gm", scope="media:read", campaign="campaign/other")):
            assert client.get(path, headers=auth).status_code == 403, auth
            assert client.get(listing, headers=auth).status_code == 403, auth
        assert client.get(path).status_code == 401
        service = headers(key, sub="service/table", role="gm", scope="media:read", token_use="service", roles=["service"])
        for auth in (gm(key), service):
            body = client.get(path, headers=auth).json()
            assert body["transcript"]["lines"][0]["text"] == "Je m'approche et je parle à Brann."
            assert body["transcript"]["provider"] == "fake-transcription"
        items = client.get(listing, headers=gm(key)).json()["items"]
        assert [item["recording_id"] for item in items] == [ident] and "transcript" not in items[0]


def test_only_the_table_records_and_only_members_speak(recorder):
    make, key, _ = recorder
    client, _ = make()
    with client:
        for auth in (gm(key), headers(key, sub="user/gm", role="gm", scope="media:generate"),
                     headers(key, sub="service/codex", role="gm", scope="media:generate", token_use="service",
                             roles=["service"])):
            assert client.post("/api/v1/session-recordings", json=opening(), headers=auth).status_code == 403
        ident = record(client, key, segments=())
        again = client.post("/api/v1/session-recordings", json=opening(), headers=table(key))
        assert again.status_code == 200 and again.json()["recording_id"] == ident  # même séance, même enregistrement
        url = f"/api/v1/session-recordings/{ident}/segments"
        assert client.post(url, json=segment(sub="user/mallory"), headers=table(key)).status_code == 403
        assert client.post(url, json=segment(audio=b"MP3...."), headers=table(key)).status_code == 422
        assert client.post(url, json=segment(), headers=gm(key)).status_code == 403
        client.post(f"/api/v1/session-recordings/{ident}/close", headers=table(key))
        assert client.post(url, json=segment(), headers=table(key)).status_code == 409
        assert client.post("/api/v1/session-recordings", json=opening(), headers=table(key)).status_code == 409


def test_a_refusal_erases_everything(recorder, settings):
    """SV-13 : un joueur refuse en cours de route ; la table efface tout l'enregistrement."""
    make, key, _ = recorder
    client, recordings = make()
    with client:
        ident = record(client, key)
        assert client.delete(f"/api/v1/session-recordings/{ident}", headers=gm(key)).status_code == 403
        assert client.delete(f"/api/v1/session-recordings/{ident}", headers=table(key)).status_code == 204
        assert client.get(f"/api/v1/session-recordings/{ident}", headers=gm(key)).status_code == 404
    assert audio_left(settings) == [] and recordings.find(ident) is None


def test_forgotten_recordings_are_closed_then_expire_without_audio(recorder, settings):
    make, key, _ = recorder
    client, recordings = make(free=False)
    with client:
        ident = record(client, key)
        with Session(recordings.engine) as session:
            found = session.get(SessionRecording, "recording/" + ident)
            found.updated_at = datetime.now(timezone.utc) - timedelta(hours=7)
            session.add(found)
            session.commit()
        run(recordings)
        assert recordings.find(ident).status == "pending"  # table perdue : elle part en transcription
        with Session(recordings.engine) as session:
            found = session.get(SessionRecording, "recording/" + ident)
            found.created_at = datetime.now(timezone.utc) - timedelta(days=8)
            session.add(found)
            session.commit()
        run(recordings)
    found = recordings.find(ident)
    assert (found.status, found.error_code, found.transcript) == ("failed", "transcription_expired", None)
    assert audio_left(settings) == []


def test_worker_transcribes_a_session_segment_behind_live_sentences():
    from fastapi.testclient import TestClient

    backend = SessionBackend(seconds=80)
    client = TestClient(create_worker(backend))
    body = {"audio": base64.b64encode(speech()).decode(), "lang": "fr", "vocabulary": ["Brann"]}
    response = client.post("/transcribe-session", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["segments"][0] == {"start": 0.5, "text": "Je pousse la porte du phare."}
    for wrong in (body | {"audio": "!!"}, body | {"extra": 1}, body | {"vocabulary": ["x" * 81]}):
        assert client.post("/transcribe-session", json=wrong).status_code == 422
    too_long = TestClient(create_worker(SessionBackend(seconds=91))).post("/transcribe-session", json=body)
    assert too_long.status_code == 422 and too_long.json()["detail"] == "audio_too_long"


def test_gm_reads_the_transcript_over_mcp_and_a_player_never(recorder):
    """MC-21 : le MJ IA lit la transcription par MCP, comme le reste de rpg-media ; un joueur jamais."""
    from .test_mcp import tool

    make, key, _ = recorder
    client, recordings = make(session_transcriber=FakeTranscriber())
    with client:
        ident = record(client, key)
        client.post(f"/api/v1/session-recordings/{ident}/close", headers=table(key))
        run(recordings)
        arguments = {"campaign_ref": "campaign/alpha", "session_ref": "hub:session/s1"}
        read = tool(client, "get_session_transcript", arguments, gm(key))
        assert not read.get("isError"), read
        assert read["structuredContent"] == client.get(f"/api/v1/session-recordings/{ident}", headers=gm(key)).json()
        player = tool(client, "get_session_transcript", arguments,
                      headers(key, sub="user/alice", role="player", scope="media:read"))
        assert player["isError"] and "Je m'approche" not in str(player)
        missing = tool(client, "get_session_transcript", arguments | {"session_ref": "hub:session/s2"}, gm(key))
        assert missing["isError"] and missing["structuredContent"]["error"]["code"] == "not_found"


class Flaky(SessionBackend):
    """Le modèle échoue sur un morceau précis (500) ; les autres passent."""
    def transcribe_segments(self, samples, lang, vocabulary):
        if self.seconds == "boom":
            raise RuntimeError("model crashed")
        return super().transcribe_segments(samples, lang, vocabulary)


def test_a_piece_the_model_cannot_transcribe_is_skipped_not_the_session(recorder, settings, caplog):
    make, key, backend = recorder
    client, recordings = make()
    calls = []

    def decode(audio):
        calls.append(audio)
        backend.seconds = "boom" if len(calls) == 1 else 3.0  # le premier morceau (le salon) fait tomber le modèle
        return ("samples", len(audio)), 3.0
    backend.decode = decode
    backend.__class__ = Flaky
    with client:
        ident = record(client, key)
        client.post(f"/api/v1/session-recordings/{ident}/close", headers=table(key))
        assert run(recordings) is True
        body = client.get(f"/api/v1/session-recordings/{ident}", headers=gm(key)).json()
    assert body["status"] == "done"
    assert [line["speaker"] for line in body["transcript"]["lines"]] == ["Alice (Ysolde)", "Alice (Ysolde)"]
    assert audio_left(settings) == []
    assert "porte du phare" not in caplog.text and MARKER.decode() not in caplog.text


def test_progress_is_kept_when_the_pc_goes_away_and_resumes(recorder, settings):
    make, key, _ = recorder
    replies = []

    def gpu(request):
        replies.append(request)
        if len(replies) == 2:
            return httpx.Response(404)  # PC éteint au second morceau
        return httpx.Response(200, json={"model": "fake-whisper", "segments": [{"start": 0, "text": f"Phrase {len(replies)}."}]})
    client, recordings = make(session_transcriber=LocalSessionTranscriber(url="http://gpu:8090", transport=httpx.MockTransport(gpu)))

    async def available():
        return True
    recordings.transcriber.available = available
    with client:
        ident = record(client, key)
        client.post(f"/api/v1/session-recordings/{ident}/close", headers=table(key))
        assert run(recordings) is False
        assert recordings.find(ident).status == "pending" and len(audio_left(settings)) == 1  # le 1er morceau est déjà effacé
        assert client.get(f"/api/v1/session-recordings/{ident}", headers=gm(key)).json()["transcript"] is None
        recordings.hold = 0.0
        assert run(recordings) is True
        body = client.get(f"/api/v1/session-recordings/{ident}", headers=gm(key)).json()
    assert [line["text"] for line in body["transcript"]["lines"]] == ["Phrase 1.", "Phrase 3."]
    assert len(replies) == 3 and audio_left(settings) == []


def test_restart_resumes_interrupted_work_and_erases_orphan_audio(recorder, settings):
    make, key, _ = recorder
    client, recordings = make(free=False)
    with client:
        ident = record(client, key)
        recordings.set_status("recording/" + ident, "running")
        orphan = settings.data_dir / "recordings" / "deadbeef"
        orphan.mkdir()
        (orphan / "1").write_bytes(speech())
        recordings.recover()
    assert recordings.find(ident).status == "pending" and len(audio_left(settings)) == 2 and not orphan.exists()


def test_a_refusal_during_the_transcription_stops_it(recorder, settings):
    make, key, _ = recorder
    client, recordings = make(session_transcriber=FakeTranscriber())

    class Refused(FakeTranscriber):
        async def transcribe_session(self, audio, lang, vocabulary):
            recordings.forget(found.id)  # un joueur refuse pendant que la nuit transcrit
            return await super().transcribe_session(audio, lang, vocabulary)
    with client:
        ident = record(client, key)
        client.post(f"/api/v1/session-recordings/{ident}/close", headers=table(key))
        found = recordings.find(ident)
        recordings.transcriber = Refused()
        assert asyncio.run(recordings.transcribe(found)) is False
        recordings.finish(found.id, None)  # la fin d'une transcription déjà lancée ne recrée rien
    assert recordings.find(ident) is None and audio_left(settings) == []


def test_a_pc_failing_on_everything_keeps_the_session_waiting(recorder, settings):
    make, key, backend = recorder

    def crash(samples, lang, vocabulary):
        raise RuntimeError("cuda broken")
    backend.transcribe_segments = crash
    client, recordings = make()
    with client:
        ident = record(client, key)
        client.post(f"/api/v1/session-recordings/{ident}/close", headers=table(key))
        assert run(recordings) is False
    assert recordings.find(ident).status == "pending" and len(audio_left(settings)) == 2


def test_expiry_keeps_the_lines_already_transcribed(recorder, settings):
    make, key, _ = recorder
    client, recordings = make(session_transcriber=FakeTranscriber())
    with client:
        ident = record(client, key)
        found = recordings.find(ident)
        first = recordings.segments(found.id)[0]
        recordings.save_piece(found, first.id, [{"at": NOW.isoformat(), "speaker_sub": "user/gm", "speaker": "Salon",
                                                 "text": "Déjà transcrit."}], None)
        recordings.finish(found.id, "transcription_expired")
        body = client.get(f"/api/v1/session-recordings/{ident}", headers=gm(key)).json()
    assert body["status"] == "done" and body["error_code"] == "transcription_expired"
    assert [line["text"] for line in body["transcript"]["lines"]] == ["Déjà transcrit."] and audio_left(settings) == []


def test_a_run_of_bad_pieces_between_good_ones_is_skipped(recorder, settings):
    make, key, backend = recorder
    count = []

    def flaky(samples, lang, vocabulary):
        count.append(1)
        if 2 <= len(count) <= 4:
            raise RuntimeError("model crashed")
        return [{"start": 0, "text": f"Phrase {len(count)}."}]
    backend.transcribe_segments = flaky
    client, recordings = make()
    pieces = [("user/alice", "Alice (Ysolde)", NOW + timedelta(seconds=i)) for i in range(5)]
    with client:
        ident = record(client, key, segments=pieces)
        client.post(f"/api/v1/session-recordings/{ident}/close", headers=table(key))
        assert run(recordings) is True
        body = client.get(f"/api/v1/session-recordings/{ident}", headers=gm(key)).json()
    assert body["status"] == "done" and [line["text"] for line in body["transcript"]["lines"]] == ["Phrase 1.", "Phrase 5."]
    assert audio_left(settings) == []
