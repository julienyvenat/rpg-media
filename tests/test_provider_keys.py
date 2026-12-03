"""Fournisseurs d'IA, lot 0 (FIP-9, FIP-24) : rpg-media reprend la clé OpenRouter du hub, sans saisie séparée, et la
déchiffre seulement au moment de l'appel ; les clés déjà enregistrées ici partent vers le hub (migration)."""
import asyncio
import json
import stat

from cryptography.fernet import Fernet
import httpx
import pytest
from sqlmodel import Session, select

from rpg_media.core.jobs import JobError
from rpg_media.core.membership import HubMembership
from rpg_media.core.personal import PersonalInput, PersonalModel, export_provider_keys, purge_local_keys
from tests.test_jobs import principal
from tests.test_personal import create, personal_queue, run  # noqa: F401


def test_media_stores_no_key_and_reads_it_from_the_hub_at_each_use(personal_queue):
    q = personal_queue
    profile = create(q)
    assert q.hub_calls == ['user/alice']
    with Session(q.store.engine) as session:
        assert session.get(PersonalModel, profile['id']).ciphertext == ''  # aucune clé en base de rpg-media
    q.hub_missing.add('user/alice')  # clé supprimée dans le hub, ou plus choisie pour les médias
    with pytest.raises(JobError, match='personal_key_missing'):
        run(q.personal_provider(profile['id'], principal()))
    with pytest.raises(JobError, match='personal_key_missing'):
        create(q)


def test_hub_client_asks_for_the_media_key_and_maps_refusals(tmp_path):
    seen = []

    def hub(request):
        seen.append((request.url.path, json.loads(request.content), request.headers['authorization']))
        owner = json.loads(request.content)['user_id']
        if owner == 'user/ok':
            return httpx.Response(200, json={'kind': 'openrouter', 'ciphertext': 'gAAAA-cipher', 'last4': 'Ab12'})
        return httpx.Response({'user/none': 404, 'user/no-media': 403}.get(owner, 503), json={})
    token = tmp_path / 'token'
    token.write_text('machine-token')
    token.chmod(0o600)
    membership = HubMembership('https://hub.test', str(token), transport=httpx.MockTransport(hub))
    assert asyncio.run(membership.member_key('user/ok')) == 'gAAAA-cipher'
    assert seen[0] == ('/api/v1/ai-providers/credential',
                       {'user_id': 'user/ok', 'kind': 'openrouter', 'purpose': 'media'}, 'Bearer machine-token')
    for owner, reason in (('user/none', 'personal_key_missing'), ('user/no-media', 'personal_key_missing'),
                          ('user/down', 'hub_unavailable')):
        with pytest.raises(JobError, match=reason):
            asyncio.run(membership.member_key(owner))


def test_existing_keys_are_reencrypted_for_the_hub_then_purged(personal_queue, tmp_path):
    q = personal_queue
    old = Fernet(Fernet.generate_key())
    new_key = Fernet.generate_key()
    with Session(q.store.engine) as session:
        for owner, kind, secret in (('user/alice', 'image', 'sk-or-alice'), ('user/alice', 'speech', 'sk-or-alice'),
                                    ('user/bob', 'image', 'sk-or-bob-1'), ('user/bob', 'speech', 'sk-or-bob-2'),
                                    ('user/eve', 'image', None)):
            session.add(PersonalModel(owner_sub=owner, kind=kind, model='paid/' + kind, budget_usd='1',
                                      ciphertext=old.encrypt(secret.encode()).decode() if secret else '',
                                      active=secret is not None))
        session.commit()
    out = tmp_path / 'export.json'
    report = export_provider_keys(q.store.engine, old, Fernet(new_key), out)
    assert report == {'exported': 1, 'conflicts': 1}  # bob a deux clés différentes : à ressaisir dans le hub
    assert stat.S_IMODE(out.stat().st_mode) == 0o600
    items = json.loads(out.read_text())['items']
    assert [(i['user_id'], i['media']) for i in items] == [('user/alice', True)]
    assert Fernet(new_key).decrypt(items[0]['ciphertext'].encode()) == b'sk-or-alice'
    assert 'sk-or' not in out.read_text()
    with pytest.raises(FileExistsError):
        export_provider_keys(q.store.engine, old, Fernet(new_key), out)  # jamais d'écrasement
    assert purge_local_keys(q.store.engine) == 4
    with Session(q.store.engine) as session:
        assert all(row.ciphertext == '' for row in session.exec(select(PersonalModel)).all())
    assert 'api_key' not in PersonalInput.model_json_schema()['properties']


def test_cli_exports_with_the_hub_master_key_then_purges(tmp_path, monkeypatch, capsys):
    from rpg_media.cli import main
    from rpg_media.config import Settings
    from rpg_media.core.storage import AssetStore
    keys = tmp_path / 'keys'
    keys.mkdir(mode=0o700)
    old_file, master_file = keys / 'old.key', keys / 'master.key'
    old_file.write_bytes(Fernet.generate_key())
    master_file.write_bytes(Fernet.generate_key())
    old_file.chmod(0o600)
    master_file.chmod(0o600)
    monkeypatch.setenv('MEDIA_DATA_DIR', str(tmp_path / 'data'))
    monkeypatch.setenv('MEDIA_CREDENTIAL_KEY_FILE', str(master_file))
    store = AssetStore(Settings.from_env())
    with Session(store.engine) as session:
        session.add(PersonalModel(owner_sub='user/alice', kind='image', model='paid/image', budget_usd='1',
                                  ciphertext=Fernet(old_file.read_bytes()).encrypt(b'sk-or-legacy-Zz99').decode()))
        session.commit()
    store.close()
    out = tmp_path / 'export.json'
    assert main(['export-provider-keys', str(out), '--old-key-file', str(old_file)]) == 0
    assert 'Exported: 1' in capsys.readouterr().out
    item = json.loads(out.read_text())['items'][0]
    assert Fernet(master_file.read_bytes()).decrypt(item['ciphertext'].encode()) == b'sk-or-legacy-Zz99'
    with pytest.raises(SystemExit, match='InvalidToken'):
        main(['export-provider-keys', str(tmp_path / 'again.json'), '--old-key-file', str(master_file)])
    assert main(['purge-local-keys']) == 0
    assert 'Purged: 1' in capsys.readouterr().out
