"""Téléchargement vérifié de la bibliothèque : `python fetch.py <library.json> <dossier>` ou `rpg-media library fetch`.

Bibliothèque standard seulement, pour tourner dans une étape Docker sans les dépendances du service. Chaque fichier est
comparé à son sha256 et à sa taille avant d'être rangé sous `<slug>.mp3` ; un fichier déjà conforme n'est pas
retéléchargé. Un contenu qui ne correspond plus au manifeste est refusé : la licence vérifiée portait sur ce contenu-là.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import urllib.request


class FetchError(RuntimeError):
    pass


def download(url: str) -> bytes:
    if not url.startswith("https://"):
        raise FetchError("https required: " + url)
    request = urllib.request.Request(url, headers={"User-Agent": "rpg-media-library/1"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return response.read(50 * 1024 * 1024 + 1)


def matches(content: bytes, item: dict) -> bool:
    return len(content) == item["size_bytes"] and hashlib.sha256(content).hexdigest() == item["sha256"]


def fetch(manifest, directory, *, open_url=None) -> list[str]:
    """Télécharge les pistes absentes ou altérées ; renvoie les identifiants téléchargés."""
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    fetched = []
    for item in json.loads(Path(manifest).read_text(encoding="utf-8")):
        if not re.fullmatch(r"track/[a-z0-9]+(-[a-z0-9]+)*", item["id"]):
            raise FetchError(f"invalid track id: {item['id']!r}")
        target = directory / (item["id"].split("/", 1)[1] + ".mp3")
        if target.is_file() and not target.is_symlink() and matches(target.read_bytes(), item):
            continue
        content = (open_url or download)(item["download_url"])
        if not matches(content, item):
            raise FetchError(f"{item['id']}: content differs from the verified manifest")
        handle, temporary = tempfile.mkstemp(dir=directory, suffix=".part")
        try:
            with os.fdopen(handle, "wb") as output:
                output.write(content)
            os.chmod(temporary, 0o644)  # mkstemp crée en 0600 : le service ne tourne pas sous l'utilisateur du build
            os.replace(temporary, target)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise
        fetched.append(item["id"])
    return fetched


def main(argv=None) -> int:
    manifest, directory = (argv if argv is not None else sys.argv[1:])
    for ident in fetch(manifest, directory):
        print(ident)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
