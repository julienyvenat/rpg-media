"""Processus à part du portrait animé (CDC Identité visuelle et sonore des PNJ v1.2, ID-14), lancé par
`GpuBackend.animate`.

LivePortrait (banc d'identité du 26/12, rendu jugé parfait par Julien le 28/12) anime un portrait d'après une vidéo de
conduite, pas d'après l'audio : le visage bouge et parle pendant la durée de la réplique, sans synchronisation labiale.
La vidéo de conduite livrée (`d0.mp4`, 3,1 s) est jouée en aller-retour, sans saut, jusqu'à cette durée. Il tourne dans
son propre environnement Python (`/opt/liveportrait-env`) : LivePortrait demande d'autres versions de bibliothèques que
les voix et les images. Demi-précision : au banc, aussi bonne et un peu plus rapide (11,9 s de calcul par seconde de
vidéo, 5 439 Mio).

Entrée (JSON sur stdin) : `{"source", "seconds", "out"}`. Sortie dans `out` : `animation.webm` (VP9, sans son,
720 px de haut au plus), le format que la TV lit déjà pour les effets visuels. Le portrait n'a pas de visage : code
de sortie non nul.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys

# Banc d'identité (rpg-platform bench/gpu/gpubench/ident_config.py) : poids figés, licence MIT vérifiée le 26/12/2026.
REPO = "KlingTeam/LivePortrait"
REVISION = "82a4fa6735ca58432b6ce39301b4b9ee066dea47"
HOME = Path(os.environ.get("GPU_LIVEPORTRAIT_HOME", "/opt/liveportrait"))
DRIVING = "assets/examples/driving/d0.mp4"
MAX_HEIGHT = 720


def download() -> None:
    """Poids (~500 Mo) dans `pretrained_weights`, lien vers le volume du cache (Dockerfile)."""
    weights = HOME / "pretrained_weights"
    weights.resolve().mkdir(parents=True, exist_ok=True)  # la cible du lien n'existe pas sur un volume neuf
    if not (weights / "liveportrait").exists():
        from huggingface_hub import snapshot_download

        snapshot_download(REPO, revision=REVISION, local_dir=weights, allow_patterns=["liveportrait/*", "insightface/*"])


def driving_commands(source: Path, seconds: float, out: Path) -> list[list[str]]:
    """Aller-retour de la vidéo de conduite, puis répété jusqu'à `seconds`."""
    cycle, driving = out / "cycle.mp4", out / "driving.mp4"
    return [
        ["ffmpeg", "-v", "error", "-y", "-i", str(source), "-filter_complex",
         "[0:v]split[a][b];[b]reverse[r];[a][r]concat=n=2:v=1:a=0[v]", "-map", "[v]", "-c:v", "libx264", "-crf", "18",
         str(cycle)],
        ["ffmpeg", "-v", "error", "-y", "-stream_loop", "-1", "-i", str(cycle), "-t", f"{seconds:.3f}", "-an",
         "-c:v", "libx264", "-crf", "18", str(driving)],
    ]


def final_command(video: Path, seconds: float, target: Path) -> list[str]:
    """WebM VP9 lisible par les navigateurs de la TV (y compris Chromium sans H.264), dimensions paires."""
    scale = f"scale='trunc(iw*min(1,{MAX_HEIGHT}/ih)/2)*2':'trunc(ih*min(1,{MAX_HEIGHT}/ih)/2)*2'"
    return ["ffmpeg", "-v", "error", "-y", "-i", str(video), "-t", f"{seconds:.3f}", "-an", "-vf", scale,
            "-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "36", "-deadline", "good", "-cpu-used", "4", "-row-mt", "1",
            "-pix_fmt", "yuv420p", str(target)]


def animated(folder: Path) -> Path:
    """La vidéo de LivePortrait, pas sa mise côte à côte (`_concat`)."""
    videos = sorted(path for path in folder.glob("*.mp4") if "_concat" not in path.name)
    if not videos:
        raise RuntimeError("no video")
    return videos[0]


def run(job: dict) -> None:
    out, seconds = Path(job["out"]), float(job["seconds"])
    download()
    for command in driving_commands(HOME / DRIVING, seconds, out):
        subprocess.run(command, check=True)
    rendered = out / "liveportrait"
    subprocess.run([sys.executable, "inference.py", "-s", job["source"], "-d", str(out / "driving.mp4"),
                    "-o", str(rendered), "--flag_use_half_precision"], cwd=HOME, check=True)
    subprocess.run(final_command(animated(rendered), seconds, out / "animation.webm"), check=True)


def main() -> int:
    run(json.load(sys.stdin))
    return 0


if __name__ == "__main__":
    sys.exit(main())
