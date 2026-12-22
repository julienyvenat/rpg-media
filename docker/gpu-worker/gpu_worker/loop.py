"""Boucle sans coupure audible (CDC Musique générée en local, MG-8), mesurée sur le signal.

Le morceau brut finit par un fondu ou un silence (banc du 22/12, rpg-platform/docs/banc-musique-gtx1080-2026-12-22.md) :
on ne le boucle jamais tel quel. On coupe les silences de bord, on cherche au-delà de 2 minutes le point de coupe dont la
fin ressemble le plus au début, puis la musique qui suit la coupe se fond en 2 s dans le début. À la jointure, le
dernier échantillon de la boucle et le premier se suivent dans le morceau d'origine : aucun saut.
Mesures et seuils repris du banc (`bench/gpu/gpubench/loop.py`, `music_config.py`).
"""
from __future__ import annotations

import math

import numpy as np

MIN_LOOP_S = 120.0
# Au plus 160 s : en WAV 32 kHz stéréo 16 bits, 20,5 Mo, sous le plafond des assets de rpg-media (20 Mio).
MAX_LOOP_S = 160.0
SAMPLE_RATE = 32_000
XFADE_S = 2.0
STEP_S = 0.5  # pas de recherche du point de coupe
SEAM_WINDOW_S = 0.5  # niveau comparé de part et d'autre de la jointure
SEAM_SPECTRUM_S = 2.0  # timbre comparé de part et d'autre de la jointure
SILENCE_DBFS = -50.0
EDGE_SILENCE_MAX_S = 1.0
JUMP_DB_MAX = 6.0
SIMILARITY_MIN = 0.8


def db(rms: float) -> float:
    return 20 * math.log10(max(rms, 1e-9))


def rms(x) -> float:
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64)))) if len(x) else 0.0


def edge_silence(mono, sr: int, from_end: bool) -> float:
    """Durée de silence (trames de 50 ms sous SILENCE_DBFS) au début ou à la fin."""
    frame = max(1, sr // 20)
    frames = len(mono) // frame
    order = range(frames - 1, -1, -1) if from_end else range(frames)
    silent = 0
    for i in order:
        if db(rms(mono[i * frame:(i + 1) * frame])) >= SILENCE_DBFS:
            break
        silent += 1
    return silent * frame / sr


def bands(x, count: int = 32):
    """Spectre moyen en bandes logarithmiques (timbre d'une fenêtre), normalisé."""
    spectrum = np.abs(np.fft.rfft(x * np.hanning(len(x))))
    edges = np.unique(np.geomspace(1, len(spectrum), count + 1).astype(int))
    values = np.log1p(np.array([spectrum[a:b].mean() for a, b in zip(edges[:-1], edges[1:])]))
    norm = np.linalg.norm(values)
    return values / norm if norm else values


def compare(tail, head, sr: int) -> tuple[float, float]:
    """(écart de niveau en dB, ressemblance du timbre de 0 à 1) entre la fin `tail` et le début `head` (mono)."""
    win, spec = int(SEAM_WINDOW_S * sr), int(SEAM_SPECTRUM_S * sr)
    jump = abs(db(rms(tail[-win:])) - db(rms(head[:win])))
    return jump, float(np.dot(bands(tail[-spec:]), bands(head[:spec])))


def junction(loop, sr: int) -> dict:
    """La boucle rejouée de la fin vers le début : silences de bord, saut de niveau, timbre, et saut d'échantillon
    rapporté au plus grand pas entre deux échantillons voisins du morceau."""
    data = np.asarray(loop, dtype=np.float32)
    data = data if data.ndim == 2 else data[None, :]
    mono = data.mean(axis=0)
    jump, similarity = compare(mono, mono, sr)
    step = float(np.max(np.abs(np.diff(data, axis=1)))) or 1e-9
    return {"duration_s": data.shape[1] / sr, "start_silence_s": edge_silence(mono, sr, False),
            "end_silence_s": edge_silence(mono, sr, True), "jump_db": jump, "similarity": similarity,
            "sample_step": float(np.max(np.abs(data[:, -1] - data[:, 0]))) / step}


def seamless(metrics: dict) -> bool:
    """Jointure sans coupure audible : pas de silence en bord, ni saut de niveau, ni changement de timbre, et le
    passage du dernier au premier échantillon n'est pas plus grand qu'un pas ordinaire du morceau."""
    return (metrics["start_silence_s"] <= EDGE_SILENCE_MAX_S and metrics["end_silence_s"] <= EDGE_SILENCE_MAX_S
            and metrics["jump_db"] <= JUMP_DB_MAX and metrics["similarity"] >= SIMILARITY_MIN
            and metrics["sample_step"] <= 1.0)


def make_loop(audio, sr: int):
    """`audio` (canaux, échantillons) ou (échantillons,), flottant entre -1 et 1. Rend (boucle, mesures) ou None si
    aucun point de coupe ne donne une jointure sans coupure (régénérer avec une autre graine). La boucle dure de
    MIN_LOOP_S à MAX_LOOP_S."""
    data = np.asarray(audio, dtype=np.float32)
    data = data if data.ndim == 2 else data[None, :]
    mono = data.mean(axis=0)
    if not np.all(np.isfinite(mono)):
        return None
    start = int(edge_silence(mono, sr, False) * sr)
    end = len(mono) - int(edge_silence(mono, sr, True) * sr)
    fade, spec = int(XFADE_S * sr), int(SEAM_SPECTRUM_S * sr)
    head = mono[start:]
    best = None
    last = min(end - fade, start + int(MAX_LOOP_S * sr))
    for cut in range(start + int(MIN_LOOP_S * sr), last + 1, int(STEP_S * sr)):
        # La coupe tombe dans la musique (ni dans le fondu final ni juste avant) : la suite fond dans le début.
        if (db(rms(mono[cut - sr:cut])) < SILENCE_DBFS or db(rms(mono[cut:cut + fade])) < SILENCE_DBFS
                or cut - start < spec):
            continue
        jump, similarity = compare(mono[start:cut], head, sr)
        if jump <= JUMP_DB_MAX and similarity >= SIMILARITY_MIN:
            score = similarity - jump / 20
            if best is None or score > best[0]:
                best = (score, cut, jump, similarity)
    if best is None:
        return None
    cut = best[1]
    loop = data[:, start:cut].copy()
    t = np.linspace(0, np.pi / 2, fade, endpoint=False, dtype=np.float32)
    loop[:, :fade] = data[:, cut:cut + fade] * np.cos(t) + data[:, start:start + fade] * np.sin(t)
    metrics = junction(loop, sr)
    if not seamless(metrics):
        return None
    return loop, {**metrics, "start_s": start / sr, "cut_s": cut / sr}


def wav(loop, sr: int) -> bytes:
    """WAV PCM 16 bits : un format sans délai d'encodeur, qui boucle à l'échantillon près (le MP3 ajoute un silence)."""
    import io
    import wave

    data = np.asarray(loop, dtype=np.float32)
    data = data if data.ndim == 2 else data[None, :]
    samples = (np.clip(data.T, -1.0, 1.0) * 32767).astype("<i2")
    output = io.BytesIO()
    with wave.open(output, "wb") as file:
        file.setnchannels(data.shape[0])
        file.setsampwidth(2)
        file.setframerate(sr)
        file.writeframes(samples.tobytes())
    return output.getvalue()
