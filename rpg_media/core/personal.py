"""Owner-only encrypted credentials and separate USD accounting."""
import os
import stat
from decimal import Decimal
from typing import Literal
from uuid import uuid4

from cryptography.fernet import Fernet
from pydantic import BaseModel, ConfigDict, Field as PydanticField, SecretStr, field_validator

from sqlmodel import Field, SQLModel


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
    api_key: SecretStr = PydanticField(min_length=1, max_length=4096, json_schema_extra={'writeOnly': True})
    budget_usd: Decimal = PydanticField(gt=0, le=1000000000)

    @field_validator('budget_usd')
    @classmethod
    def finite_budget(cls, value):
        if not value.is_finite():
            raise ValueError('Invalid budget')
        return value


def credential_cipher():
    path = os.environ.get('MEDIA_CREDENTIAL_KEY_FILE')
    if not path:
        return None
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(descriptor, 'rb') as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
                return None
            key = file.read(129).strip()
        return Fernet(key) if len(key) == 44 else None
    except Exception:
        return None


def personal_view(profile):
    return {key: getattr(profile, key) for key in ('id', 'provider', 'kind', 'model', 'budget_usd', 'version', 'active')}
