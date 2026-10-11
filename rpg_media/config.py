from dataclasses import dataclass
import os
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    database_url: str
    max_asset_bytes: int = 20 * 1024 * 1024
    development: bool = False
    issuer: str = "https://hub.jdr.yvenat.eu"
    jwks_file: Path | None = None
    jwks_url: str = "https://hub.jdr.yvenat.eu/.well-known/jwks.json"

    @classmethod
    def from_env(cls):
        data = Path(os.environ.get("MEDIA_DATA_DIR", "./var/media"))
        mode = os.environ.get("MEDIA_DEVELOPMENT", "false")
        if mode not in ("true", "false"):
            raise ValueError("Invalid development mode")
        maximum = int(os.environ.get("MEDIA_MAX_ASSET_BYTES", str(20 * 1024 * 1024)))
        if maximum <= 0:
            raise ValueError("Invalid asset size limit")
        jwks_file = os.environ.get("MEDIA_JWKS_FILE")
        if jwks_file and mode != "true":
            raise ValueError("File JWKS is only allowed in explicit development mode")
        return cls(data, os.environ.get("MEDIA_DATABASE_URL", "sqlite:///" + str(data / "media.sqlite")),
                   maximum, mode == "true", os.environ.get("MEDIA_JWT_ISSUER", "https://hub.jdr.yvenat.eu"),
                   Path(jwks_file) if jwks_file else None,
                   os.environ.get("MEDIA_JWKS_URL", "https://hub.jdr.yvenat.eu/.well-known/jwks.json"))
