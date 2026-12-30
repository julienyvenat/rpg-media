from __future__ import annotations

from decimal import Decimal
import hashlib
import io
import os
from pathlib import Path
import re
import tempfile
from uuid import UUID

from PIL import Image
from sqlalchemy import and_, event, func, inspect, or_, text
from sqlmodel import Session, SQLModel, create_engine, select

from rpg_media.config import Settings
from .models import Asset

TYPES = {"portrait", "scene", "battlemap", "cover", "map", "item", "voice", "music", "animation"}
EXTENSIONS = {"image/png":"png", "image/jpeg":"jpg", "audio/mpeg":"mp3", "audio/wav":"wav", "video/webm":"webm"}


def may_read(asset: Asset, principal: dict) -> bool:
    role = principal["campaigns"].get(asset.campaign_ref)
    if principal["token_use"] == "service":
        if asset.campaign_ref is None:
            # Studio preparation assets: only the preparation services (media:prepare), never a campaign service.
            return "media:prepare" in (principal.get("scope") or []) and asset.generation_parameters.get("preparation") is True
        return role == "gm"
    owner = asset.owner_sub == principal["sub"] and asset.campaign_ref is None
    return (owner or role == "gm"
            or (role == "player" and asset.revealed))


class AssetStore:
    def __init__(self, settings: Settings):
        self.settings = settings
        settings.data_dir.mkdir(parents=True, exist_ok=True)
        self.blobs = settings.data_dir / "blobs"
        self.blobs.mkdir(exist_ok=True)
        if self.blobs.is_symlink() or settings.data_dir.is_symlink():
            raise ValueError("Invalid storage directory")
        if not settings.database_url.startswith("sqlite:///"):
            raise ValueError("Only SQLite storage is supported in v1")
        self.engine = create_engine(settings.database_url, connect_args={"check_same_thread":False, "timeout":30})
        @event.listens_for(self.engine, "connect")
        def configure(dbapi, _):
            dbapi.execute("PRAGMA busy_timeout=30000")
            dbapi.execute("PRAGMA foreign_keys=ON")
        SQLModel.metadata.create_all(self.engine)
        # Additive migration for assets created before speech parameters existed.
        with self.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            if "visibility_version" not in {column["name"] for column in inspect(connection).get_columns("asset")}:
                connection.execute(text("ALTER TABLE asset ADD COLUMN visibility_version INTEGER NOT NULL DEFAULT 1"))
            if "generation_parameters" not in {column["name"] for column in inspect(connection).get_columns("asset")}:
                connection.execute(text("ALTER TABLE asset ADD COLUMN generation_parameters JSON NOT NULL DEFAULT '{}'"))

    def close(self):
        self.engine.dispose()

    def blob_path(self, asset: Asset) -> Path:
        digest = asset.content_sha256
        if not re.fullmatch(r"[0-9a-f]{64}", digest) or asset.mime not in EXTENSIONS:
            raise ValueError("Invalid stored asset")
        path = self.blobs / digest[:2] / (digest + "." + EXTENSIONS[asset.mime])
        if path.parent.is_symlink() or path.is_symlink():
            raise ValueError("Invalid stored asset")
        return path

    def _stage(self, content: bytes, **metadata) -> Asset:
        mime = metadata.get("mime")
        if (not content or len(content) > self.settings.max_asset_bytes or mime not in EXTENSIONS
                or metadata.get("type") not in TYPES or metadata.get("lang", "en") not in ("en", "fr")):
            raise ValueError("Invalid asset")
        if metadata["type"] in ("voice", "music") and not mime.startswith("audio/"):
            raise ValueError("Invalid asset format")
        # Portrait animé (ID-14) : seul type vidéo.
        if (metadata["type"] == "animation") != (mime == "video/webm"):
            raise ValueError("Invalid asset format")
        if metadata["type"] not in ("voice", "music", "animation") and not mime.startswith("image/"):
            raise ValueError("Invalid asset format")
        if mime.startswith("image/"):
            try:
                with Image.open(io.BytesIO(content)) as picture:
                    expected = "PNG" if mime == "image/png" else "JPEG"
                    if picture.format != expected or picture.width * picture.height > 16_000_000:
                        raise ValueError("Invalid image")
                    picture.verify()
            except Exception:
                raise ValueError("Invalid image") from None
        elif mime == "video/webm" and not content.startswith(b"\x1a\x45\xdf\xa3"):
            raise ValueError("Invalid video")
        elif mime == "audio/wav" and not (content.startswith(b"RIFF") and content[8:12] == b"WAVE"):
            raise ValueError("Invalid audio")
        elif mime == "audio/mpeg" and not (content.startswith(b"ID3") or (len(content)>1 and content[0]==255 and content[1]&224==224)):
            raise ValueError("Invalid audio")
        amount = Decimal(str(metadata.get("cost_amount", "0")))
        if not amount.is_finite() or amount < 0:
            raise ValueError("Invalid cost")
        # All accepted metadata is copied from a validated job, never paths supplied by callers.
        digest = hashlib.sha256(content).hexdigest()
        asset = Asset(**metadata, size_bytes=len(content), content_sha256=digest)
        path = self.blob_path(asset)
        path.parent.mkdir(exist_ok=True)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".asset-", delete=False) as output:
                temporary = Path(output.name)
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
            temporary = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return asset

    def create_many(self, entries) -> list[Asset]:
        assets=[self._stage(content,**metadata) for content,metadata in entries]
        with Session(self.engine) as session:
            session.add_all(assets)
            session.commit()
            for asset in assets:
                session.refresh(asset)
        return assets

    def create(self, content: bytes, **metadata) -> Asset:
        return self.create_many([(content,metadata)])[0]

    def get(self, ident: str, principal: dict) -> Asset | None:
        try:
            canonical = str(UUID(ident))
        except ValueError:
            return None
        if ident != canonical:
            return None
        with Session(self.engine) as session:
            asset = session.get(Asset, "asset/" + ident)
        return asset if asset is not None and may_read(asset, principal) else None

    def list(self, principal, *, universe_ref=None, campaign_ref=None, type=None, revealed=None, limit=50, offset=0):
        gm=[ref for ref,role in principal['campaigns'].items() if role=='gm']
        if principal['token_use']=='service':
            visible=Asset.campaign_ref.in_(gm)
        else:
            players=[ref for ref,role in principal['campaigns'].items() if role=='player']
            visible=or_(Asset.campaign_ref.in_(gm),
                and_(Asset.owner_sub==principal['sub'],Asset.campaign_ref==None),
                and_(Asset.campaign_ref.in_(players),Asset.revealed==True))
        conditions=[visible]
        if universe_ref is not None:
            conditions.append(Asset.universe_ref==universe_ref)
        if campaign_ref is not None:
            conditions.append(Asset.campaign_ref==campaign_ref)
        if type is not None:
            conditions.append(Asset.type==type)
        if revealed is not None:  # after visibility: narrows what the caller may see, never widens it
            conditions.append(Asset.revealed==revealed)
        with Session(self.engine) as session:
            total=session.exec(select(func.count()).select_from(Asset).where(*conditions)).one()
            items=session.exec(select(Asset).where(*conditions).order_by(Asset.created_at,Asset.id).offset(offset).limit(limit)).all()
        return items,total
