"""Routes REST de la bibliothèque libre de droits (CDC Pupitre d'ambiance, lot 0) : catalogue et fichiers audio.

Lecture seule pour tout compte authentifié (`media:read`), sans campagne : la bibliothèque est commune à la plateforme.
Manifeste : `MEDIA_LIBRARY_MANIFEST` (celui du paquet par défaut) ; fichiers : `MEDIA_LIBRARY_DIR`.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

from fastapi import Depends, HTTPException, Query
from fastapi.responses import FileResponse

from rpg_media.core.auth import read_principal
from rpg_media.library import AMBIANCES, DEFAULT_STYLE, STYLES, Track, load_library


def vocabulary(values):
    return [{"id": ident, "label": label} for ident, label in values.items()]


def register_library(app, manifest, directory):
    library = load_library(manifest)
    directory = Path(directory)
    app.state.library = library

    def available(item: Track):
        path = directory / item.filename
        return path.is_file() and not path.is_symlink() and path.stat().st_size == item.size_bytes \
            and os.access(path, os.R_OK)

    def view(item: Track):
        data = item.model_dump(mode="json", exclude={"sha256", "download_url", "size_bytes"})
        # `source_url` : adresse publique d'origine du même fichier (licence libre), pour un lecteur hors plateforme
        # comme Music Assistant (lot 4, PA-12), qui ne peut pas présenter de jeton de la plateforme.
        return {**data, "available": available(item), "audio_url": f"/api/v1/library/tracks/{item.slug}/audio",
                "source_url": item.download_url}

    @app.get("/api/v1/library")
    async def catalog(ambiance: Literal[tuple(AMBIANCES)] | None = None, style: Literal[tuple(STYLES)] | None = None,
                      kind: Literal["music", "sfx"] | None = Query(default=None), principal=Depends(read_principal)):
        return {"ambiances": vocabulary(AMBIANCES), "styles": vocabulary(STYLES), "default_style": DEFAULT_STYLE,
                "items": [view(t) for t in library.tracks(ambiance=ambiance, style=style, kind=kind)]}

    @app.get("/api/v1/library/tracks/{slug}/audio")
    async def audio(slug: str, principal=Depends(read_principal)):
        item = library.get("track/" + slug)
        if item is None or not available(item):
            raise HTTPException(404)
        return FileResponse(directory / item.filename, media_type="audio/mpeg",
                            headers={"Cache-Control": "private, max-age=86400"})
