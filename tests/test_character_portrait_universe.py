"""Portraits des joueurs et direction artistique de l'univers (CDC « Direction artistique par univers », lot 5 : DAU-6,
DAU-8 et DAU-16) : la fiche s'applique aux portraits que characters demande, et characters fait refaire un portrait
existant au style courant pour le proposer au joueur."""
import asyncio

import pytest
from sqlmodel import Session, select

from rpg_media.core.jobs import MUSIC_PRIORITY
from rpg_media.core.models import Asset, Job
from .test_art_direction import GOTHIC, NEON, UNIVERSE, media  # noqa: F401
from .test_character_portrait_contract import free_provider, service
from .test_storage import headers, settings  # noqa: F401

OWNER = {"owner_sub": "user/alice", "campaign_ref": "campaign/alpha"}
IMAGE = {"type": "portrait", "prompt": "A weary lighthouse keeper", "width": 64, "height": 64}


@pytest.fixture
def portraits(media, monkeypatch):  # noqa: F811
    client, key, reader = media

    async def membership(actor, campaign):
        if campaign is None:
            return "active"
        if actor["sub"].startswith("service/"):
            return "gm"
        return "player" if actor["sub"] in ("user/alice", "user/bob") and campaign == "campaign/alpha" else None
    client.app.state.queue.membership = membership
    free_provider(client, monkeypatch)
    return client, key, reader


def generate(client, key, **changes):
    return client.post("/api/v1/character-portraits/jobs", json=OWNER | {"image": IMAGE} | changes,
                       headers=service(key, "media:generate"))


def finished(client, job_id):
    asyncio.run(client.app.state.queue.run_one())
    with Session(client.app.state.store.engine) as session:
        job = session.get(Job, job_id)
        assert job.status == "done", job.error_code
        return session.get(Asset, job.asset_ids[0])


def restyle(client, key, asset_id, scope="media:generate", **changes):
    body = OWNER | {"universe_ref": UNIVERSE, "asset_ref": "media:" + asset_id} | changes
    return client.post("/api/v1/character-portraits/restyle", json=body, headers=service(key, scope))


def test_a_player_portrait_follows_the_sheet_of_its_universe(portraits):
    """DAU-6 et DAU-8 : la fiche de l'univers s'applique au portrait ; sa révision est gardée sur l'asset."""
    client, key, reader = portraits
    response = generate(client, key, universe_ref=UNIVERSE)
    assert response.status_code == 202, response.text
    with Session(client.app.state.store.engine) as session:
        request = session.get(Job, response.json()["id"]).request
    assert reader.calls == [(UNIVERSE, "campaign/alpha")]
    assert request["image"]["prompt"].startswith("Art direction: Dark engraving, mist.")
    assert request["input_prompt"] == IMAGE["prompt"] and request["universe_ref"] == UNIVERSE
    asset = finished(client, response.json()["id"])
    assert asset.universe_ref == UNIVERSE and asset.owner_sub == "user/alice"
    assert asset.generation_parameters["art_direction"]["revision"] == 3
    assert "engraving" not in response.text.lower() and IMAGE["prompt"] not in response.text


def test_without_universe_the_charter_applies_and_outside_a_campaign_no_universe(portraits):
    client, key, reader = portraits
    plain = generate(client, key)
    assert plain.status_code == 202 and reader.calls == []
    with Session(client.app.state.store.engine) as session:
        assert "art_direction" not in session.get(Job, plain.json()["id"]).request
    # Characters ne rattache un univers qu'à un personnage de campagne : sans campagne, aucun lien n'est prouvé (§7).
    assert generate(client, key, campaign_ref=None, universe_ref=UNIVERSE).status_code == 422
    assert generate(client, key, universe_ref="codex:universe/Bad Slug").status_code == 422


def test_restyle_redoes_the_same_portrait_at_the_current_sheet_in_background(portraits):
    """DAU-16 : même demande d'origine (pas la consigne habillée par la charte), fiche courante, derrière la file."""
    client, key, reader = portraits
    original = finished(client, generate(client, key).json()["id"])
    response = restyle(client, key, original.id)
    assert response.status_code == 202, response.text
    assert response.headers["cache-control"] == "no-store"
    assert IMAGE["prompt"] not in response.text and "engraving" not in response.text.lower()
    with Session(client.app.state.store.engine) as session:
        job = session.get(Job, response.json()["id"])
        assert job.priority == MUSIC_PRIORITY and job.owner_sub == "user/alice" and job.campaign_ref == "campaign/alpha"
        assert job.request["input_prompt"] == IMAGE["prompt"]
        assert job.request["image"]["prompt"].startswith("Art direction: Dark engraving, mist.")
        assert job.request["image"]["prompt"].count(IMAGE["prompt"]) == 1
        assert job.request["character_delegator"]["sub"] == "service/characters"
    assert response.json()["priority"] == "background"
    # Même fiche : même job (le joueur ne reçoit pas deux propositions identiques).
    assert restyle(client, key, original.id).json()["id"] == response.json()["id"]
    restyled = finished(client, response.json()["id"])
    assert restyled.id != original.id and restyled.generation_parameters["art_direction"]["revision"] == 3
    # Le nouveau portrait appartient au même joueur et à la même campagne : la preuve de propriété l'accepte.
    proof = client.post(f"/api/v1/assets/{restyled.id.removeprefix('asset/')}/verify-character-portrait",
                        json=OWNER, headers=service(key, "media:read"))
    assert proof.status_code == 200 and proof.json()["valid"] is True
    # Nouvelle révision de la fiche : un autre job, depuis le portrait refait comme depuis l'original.
    reader.value = NEON
    again = restyle(client, key, restyled.id)
    assert again.status_code == 202 and again.json()["id"] != response.json()["id"]
    with Session(client.app.state.store.engine) as session:
        assert session.get(Job, again.json()["id"]).request["input_prompt"] == IMAGE["prompt"]


def test_restyle_refusals_reveal_nothing(portraits):
    client, key, reader = portraits
    asset = finished(client, generate(client, key).json()["id"])
    # Un autre joueur, une autre campagne, un asset inconnu : 404 uniforme.
    assert restyle(client, key, asset.id, owner_sub="user/bob").status_code == 404
    assert restyle(client, key, asset.id, campaign_ref="campaign/beta").status_code in (403, 404)
    assert restyle(client, key, "asset/00000000-0000-0000-0000-000000000000").status_code == 404
    # Seul service/characters avec media:generate ; jamais un joueur ni le MJ directement.
    assert restyle(client, key, asset.id, scope="media:read").status_code == 403
    body = OWNER | {"universe_ref": UNIVERSE, "asset_ref": "media:" + asset.id}
    for role in ("player", "gm"):
        denied = client.post("/api/v1/character-portraits/restyle", json=body,
                             headers=headers(key, role=role, scope="media:generate"))
        assert denied.status_code == 403
    # Entrées strictes : campagne obligatoire, pas de prompt ni de priorité fournis par l'appelant.
    assert restyle(client, key, asset.id, campaign_ref=None).status_code == 422
    assert restyle(client, key, asset.id, prompt="other").status_code == 422
    assert restyle(client, key, asset.id, priority="normal").status_code == 422
    # Sans fiche lisible, rien à proposer : pas de job sous la charte.
    reader.value = None
    missing = restyle(client, key, asset.id)
    assert missing.status_code == 422 and missing.json()["error"]["details"][0]["code"] == "art_direction_unavailable"
    with Session(client.app.state.store.engine) as session:
        assert len(session.exec(select(Job)).all()) == 1


def test_a_player_cannot_use_background_priority_directly(portraits):
    client, key, _ = portraits
    body = {"image": IMAGE, "campaign_ref": "campaign/alpha", "universe_ref": UNIVERSE, "provider": "fake-image",
            "priority": "background"}
    assert client.post("/api/v1/images", json=body,
                       headers=headers(key, role="player", scope="media:generate")).status_code == 403


def test_restyle_under_an_unchanged_sheet_gives_back_the_original_job(portraits):
    """Portrait déjà fait à la fiche courante : le restyle rend son propre job, characters n'a rien à proposer."""
    client, key, _ = portraits
    original = generate(client, key, universe_ref=UNIVERSE)
    asset = finished(client, original.json()["id"])
    again = restyle(client, key, asset.id)
    assert again.status_code == 202 and again.json()["id"] == original.json()["id"]
    assert again.json()["asset_ids"] == [asset.id]
