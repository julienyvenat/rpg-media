from typing import Literal

from pydantic import BaseModel, Field


class LocalizedText(BaseModel):
    en: str | None
    fr: str | None


class ArtDirectionUsed(BaseModel):
    revision: int
    source: Literal['universe','campaign']


class AssetView(BaseModel):
    id: str
    type: Literal['portrait','scene','battlemap','cover','map','item','voice','music','animation']
    mime: str
    size_bytes: int
    content_sha256: str
    universe_ref: str | None
    campaign_ref: str | None
    title: LocalizedText
    display_title: str | None
    provider: str
    model: str
    lang: Literal['en','fr']
    cost_amount: str | None
    cost_status: Literal['known', 'private'] = 'known'
    cost_currency: str
    created_at: str
    provenance: dict
    revealed: bool
    visibility_version: int
    url: str
    # CDC Direction artistique par univers, DAU-8 : version de la fiche suivie ; None sous la charte commune.
    art_direction: ArtDirectionUsed | None = None


class AssetPage(BaseModel):
    items: list[AssetView]
    total: int
    limit: int
    offset: int


class CostEstimate(BaseModel):
    amount: str | None
    currency: Literal['EUR','USD']
    basis: str | None = None


class AudioSegment(BaseModel):
    index: int
    text: str
    asset_id: str
    url: str


class JobView(BaseModel):
    id: str
    status: Literal['queued','running','done','failed']
    asset_ids: list[str]
    error_code: str | None
    created_at: str
    updated_at: str
    provider: str
    model: str
    cost_estimate: CostEstimate
    segments: list[AudioSegment] = Field(default_factory=list)
    # CDC Messages d'erreur guidés, lot 2 : le job qui regénère ce job en échec.
    regenerated_by: str | None = None
    # CDC Accès rapide aux tables, lot 5 : « anticipated » passe devant les jobs ordinaires et s'annule tant qu'il attend.
    priority: Literal['normal','anticipated','background'] = 'normal'


class StyleView(BaseModel):
    id: str
    name: LocalizedText
    display_name: str
    version: int
    universe_ref: str | None
    formats: dict[str,list[int]]


class StylePage(BaseModel):
    items: list[StyleView]
    total: int
    limit: int
    offset: int
