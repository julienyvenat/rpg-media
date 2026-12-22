"""Processus à part de la musique générée (CDC Musique générée en local, lot 1), lancé par `GpuBackend.music`.

La voix et la musique ne tiennent pas ensemble sur la GTX 1080 (banc du 22/12) : le serveur décharge son modèle, puis
lance ce processus, qui charge ACE-Step 1.5, génère, prépare la boucle et se termine. La VRAM revient alors au niveau
du bureau. Il tourne dans son propre environnement Python (`/opt/music`, Python 3.12) : ACE-Step 1.5 exige d'autres
versions de bibliothèques que les voix et les images.

Entrée (JSON sur stdin) : `{"prompt", "bpm", "seeds", "out"}`, plus `lyrics` et `vocal_language` pour une chanson
(lot 5). Sortie dans `out` : `loop.wav` et `result.json` (`{"seed", "duration_s", "jump_db", …}`, `{"seed", "song":
true, "duration_s", "start_s"}` pour une chanson, ou `{"error": "loop_not_found"}`). Jamais le prompt ni les paroles
dans les journaux.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from . import loop

# Banc musique (rpg-platform bench/gpu/gpubench/music_config.py) : révisions figées, licence MIT vérifiée le 20/12/2026.
REPO = "ACE-Step/Ace-Step1.5"
REVISION = "19671f406d603126926c1b7e2adc169acbcade22"
CHECKPOINTS = Path(os.environ.get("GPU_MUSIC_CHECKPOINTS", "/cache/musique/ace15"))
REQUEST_S = 180.0  # MG-8 : 3 min demandées, la boucle en garde au moins 2 après la coupe
SONG_S = 120.0  # chanson (lot 5) : 2 min, sous le plafond des assets ; le banc chantait 60 s
VRAM_MARGIN_BYTES = 256 * 1024 * 1024


def download() -> Path:
    from huggingface_hub import snapshot_download

    # ACE-Step exige le modèle de langue 1.7B dans le dossier principal ; sans lui, il retélécharge tout le dépôt.
    snapshot_download(REPO, revision=REVISION, local_dir=CHECKPOINTS,
                      allow_patterns=["config.json", "vae/*", "Qwen3-Embedding-0.6B/*", "acestep-v15-turbo/*",
                                      "acestep-5Hz-lm-1.7B/*"])
    return CHECKPOINTS


def load(path: Path):
    """ACE-Step 1.5 turbo en bf16 avec délestage sur le processeur : le fp16 donne des NaN, tout sur la carte ne tient
    pas (banc du 22/12 : 11 s de chargement, 6 431 Mio)."""
    import torch

    # Sous Windows (WDDM), un dépassement de la carte déborde en mémoire partagée au lieu d'échouer : tout devient des
    # centaines de fois plus lent. Le processus est limité à la VRAM libre, moins une marge.
    free, total = torch.cuda.mem_get_info()
    torch.cuda.set_per_process_memory_fraction(max(free - VRAM_MARGIN_BYTES, 0) / total)
    os.environ["ACESTEP_CHECKPOINTS_DIR"] = str(path)
    # ACE-Step choisit le fp16 sous la capacité 8.0 ; le bf16 y est émulé par PyTorch (plus lent, sans NaN).
    from acestep import gpu_config

    gpu_config.cuda_supports_bfloat16 = lambda *args, **kwargs: True
    from acestep.handler import AceStepHandler

    dit = AceStepHandler()
    message, ok = dit.initialize_service(project_root=str(path), config_path="acestep-v15-turbo", device="cuda",
                                         offload_to_cpu=True)
    if not ok:
        raise RuntimeError(f"ACE-Step 1.5 ne se charge pas : {message}"[:1500])
    return dit


def generate(dit, prompt: str, bpm: int | None, seed: int, lyrics: str | None = None, vocal_language: str | None = None):
    """(audio (canaux, échantillons) float32, fréquence) ; instrumental, ou chanté avec des paroles (MG-12, réglages
    du banc : `music_case.py`)."""
    from acestep.inference import GenerationConfig, GenerationParams, generate_music

    params = GenerationParams(caption=prompt, lyrics=lyrics or "[Instrumental]", instrumental=lyrics is None,
                              vocal_language=vocal_language or "unknown", bpm=bpm,
                              duration=SONG_S if lyrics else REQUEST_S, inference_steps=8, shift=3.0, seed=seed,
                              thinking=False, use_cot_caption=False, use_cot_language=False)
    config = GenerationConfig(batch_size=1, use_random_seed=False, seeds=[seed])
    result = generate_music(dit, None, params, config, save_dir=None)
    if not result.success or not result.audios:
        raise RuntimeError("génération refusée par ACE-Step")
    audio = result.audios[0]
    return audio["tensor"].float().cpu().numpy(), int(audio.get("sample_rate") or 48000)


def resampled(audio, sr: int):
    """Ramène les 48 kHz d'ACE-Step à 32 kHz (loop.SAMPLE_RATE) : la boucle reste sous le plafond des assets."""
    if sr <= loop.SAMPLE_RATE:
        return audio, sr
    from math import gcd

    from scipy.signal import resample_poly

    divisor = gcd(loop.SAMPLE_RATE, sr)
    return resample_poly(audio, loop.SAMPLE_RATE // divisor, sr // divisor, axis=-1), loop.SAMPLE_RATE


def run(job: dict, *, engine=None) -> dict:
    """Essaie chaque graine jusqu'à une boucle sans coupure ; `engine` (load, generate) remplace ACE-Step en test."""
    out = Path(job["out"])
    load_model, generate_audio = engine or ((lambda: load(download())), generate)
    dit = load_model()
    lyrics = job.get("lyrics")
    for seed in job["seeds"]:
        if lyrics:  # chanson : jamais coupée en boucle, une coupe tomberait au milieu d'un vers
            audio, sr = resampled(*generate_audio(dit, job["prompt"], job.get("bpm"), seed, lyrics,
                                                  job.get("vocal_language")))
            sung = loop.make_song(audio, sr)
            if sung is not None:
                (out / "loop.wav").write_bytes(loop.wav(sung[0], sr))
                return {"seed": seed, "song": True, **sung[1]}
            continue
        audio, sr = resampled(*generate_audio(dit, job["prompt"], job.get("bpm"), seed))
        made = loop.make_loop(audio, sr)
        if made is not None:
            looped, metrics = made
            (out / "loop.wav").write_bytes(loop.wav(looped, sr))
            return {"seed": seed, **metrics}
    return {"error": "loop_not_found"}


def main() -> int:
    job = json.load(sys.stdin)
    result = run(job)
    (Path(job["out"]) / "result.json").write_text(json.dumps(result), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
