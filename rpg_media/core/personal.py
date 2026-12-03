"""Owner-only personal models (key read from the hub) and separate USD accounting."""
import json
import logging
import os
from decimal import Decimal
from typing import Literal
from uuid import uuid4

from cryptography.fernet import Fernet
from rpg_kit.secrets import PrivateFileError, read_private_file
from pydantic import BaseModel, ConfigDict, Field as PydanticField, field_validator

from sqlmodel import Field, Session, SQLModel, select

logger = logging.getLogger(__name__)


class PersonalModel(SQLModel, table=True):
    id: str = Field(default_factory=lambda: str(uuid4()), primary_key=True)
    owner_sub: str = Field(index=True)
    provider: str = 'openrouter'
    kind: str
    model: str
    ciphertext: str
    budget_usd: str
    version: int = 1
    active: bool = True


class PersonalReservation(SQLModel, table=True):
    job_id: str = Field(primary_key=True, foreign_key='job.id')
    profile_id: str = Field(index=True)
    reserved_usd: str
    actual_usd: str | None = None
    observed_usd: str | None = None
    status: str = 'reserved'


class PersonalInput(BaseModel):
    model_config = ConfigDict(extra='forbid')
    provider: Literal['openrouter'] = 'openrouter'
    kind: Literal['image', 'speech']
    model: str = PydanticField(min_length=1, max_length=200, pattern=r'^[a-zA-Z0-9][a-zA-Z0-9._:/-]*$')
    # Plus de clé ici (FIP-9) : la clé OpenRouter est enregistrée une seule fois dans le hub (« Mes fournisseurs d'IA »).
    budget_usd: Decimal = PydanticField(gt=0, le=1000000000)

    @field_validator('budget_usd')
    @classmethod
    def finite_budget(cls, value):
        if not value.is_finite():
            raise ValueError('Invalid budget')
        return value


def credential_cipher(path=None):
    """Clé maître Fernet partagée avec le hub (MEDIA_CREDENTIAL_KEY_FILE) ; ``path`` : une autre clé (migration)."""
    path = path or os.environ.get('MEDIA_CREDENTIAL_KEY_FILE')
    if not path:
        return None
    try:
        # rpg_kit checks the parent directory (owner, not group/other-writable), no symlink, 0600 owner-only.
        key = read_private_file(path, 129).strip()
    except PrivateFileError as error:
        if error.reason == 'missing':
            logger.info('Personal models disabled: credential key file not found (BYOK not configured)')
        else:
            logger.warning('Personal models disabled: credential key file refused (%s: %s)', type(error).__name__, error)
        return None
    except Exception as error:  # never log the key material, only the exception type
        logger.warning('Personal models disabled: credential key file unreadable (%s)', type(error).__name__)
        return None
    try:
        if len(key) != 44:
            raise ValueError('invalid length')
        return Fernet(key)
    except Exception as error:
        logger.warning('Personal models disabled: credential key is not a valid Fernet key (%s)', type(error).__name__)
        return None


def personal_view(profile):
    return {key: getattr(profile, key) for key in ('id', 'provider', 'kind', 'model', 'budget_usd', 'version', 'active')}


def export_provider_keys(engine, old_cipher, new_cipher, path):
    """Migration (FIP-9) : chaque clé OpenRouter encore chiffrée ici avec l'ancienne clé est rechiffrée avec la clé
    maître du hub et écrite dans un fichier 0600 pour « rpg-hub import-provider-keys ». Un membre qui avait deux clés
    différentes n'est pas exporté (conflit) : il la ressaisit dans le hub. Le fichier n'est jamais écrasé."""
    keys, conflicts = {}, set()
    with Session(engine) as session:
        for row in session.exec(select(PersonalModel).where(PersonalModel.active == True)).all():  # noqa: E712
            if not row.ciphertext:
                continue
            key = old_cipher.decrypt(row.ciphertext.encode()).decode()
            if keys.setdefault(row.owner_sub, key) != key:
                conflicts.add(row.owner_sub)
    items = [{'user_id': owner, 'ciphertext': new_cipher.encrypt(key.encode()).decode(), 'media': True}
             for owner, key in sorted(keys.items()) if owner not in conflicts and owner.startswith('user/')]
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'w') as handle:
        json.dump({'items': items}, handle)
    return {'exported': len(items), 'conflicts': len(conflicts)}


def purge_local_keys(engine):
    """Après l'import dans le hub : efface les anciens textes chiffrés de rpg-media. Renvoie le nombre effacé."""
    with Session(engine) as session:
        rows = session.exec(select(PersonalModel).where(PersonalModel.ciphertext != '')).all()
        for row in rows:
            row.ciphertext = ''
            session.add(row)
        session.commit()
        return len(rows)
