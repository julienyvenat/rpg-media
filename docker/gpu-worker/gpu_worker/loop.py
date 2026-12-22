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
MAX_INTRO_S = 30.0  # début de la boucle cherché dans les 30 premières secondes (introduction sautée)
CANDIDATES = 8  # points de coupe essayés, du meilleur au moins bon, avant de rendre la main (autre graine)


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
    """La boucle rejouée de la fin vers le début : silences de bord, saut de niveau, timbre, saut d'échantillon
    rapporté au plus grand pas entre deux échantillons voisins, et le passage fondu (les XFADE_S premières secondes)
    comparé à ce qui l'entoure, la fin de la boucle avant lui et la suite du début après lui : niveau (`fade_jump_db`,
    la bosse d'un fondu à puissance constante sur deux passages corrélés y compris) et timbre (`fade_similarity`)."""
    data = np.asarray(loop, dtype=np.float32)
    data = data if data.ndim == 2 else data[None, :]
    mono = data.mean(axis=0)
    jump, similarity = compare(mono, mono, sr)
    step = float(np.max(np.abs(np.diff(data, axis=1)))) or 1e-9
    fade = int(XFADE_S * sr)
    blend, before, after = mono[:fade], mono[-fade:], mono[fade:2 * fade]
    fade_jump = max(abs(db(rms(blend)) - db(rms(before))), abs(db(rms(blend)) - db(rms(after))))
    fade_similarity = min(float(np.dot(bands(blend), bands(before))), float(np.dot(bands(blend), bands(after))))
    return {"duration_s": data.shape[1] / sr, "start_silence_s": edge_silence(mono, sr, False),
            "end_silence_s": edge_silence(mono, sr, True), "jump_db": jump, "similarity": similarity,
            "sample_step": float(np.max(np.abs(data[:, -1] - data[:, 0]))) / step,
            "fade_jump_db": fade_jump, "fade_similarity": fade_similarity}


def seamless(metrics: dict) -> bool:
    """Jointure sans coupure audible : pas de silence en bord, ni saut de niveau, ni changement de timbre, et le
    passage du dernier au premier échantillon n'est pas plus grand qu'un pas ordinaire du morceau."""
    return (metrics["start_silence_s"] <= EDGE_SILENCE_MAX_S and metrics["end_silence_s"] <= EDGE_SILENCE_MAX_S
            and metrics["jump_db"] <= JUMP_DB_MAX and metrics["similarity"] >= SIMILARITY_MIN
            and metrics["sample_step"] <= 1.0
            and metrics["fade_jump_db"] <= JUMP_DB_MAX and metrics["fade_similarity"] >= SIMILARITY_MIN)


def make_loop(audio, sr: int):
    """`audio` (canaux, échantillons) ou (échantillons,), flottant entre -1 et 1. Rend (boucle, mesures) ou None si
    aucune paire (début, coupe) ne donne une jointure sans coupure (régénérer avec une autre graine). La boucle dure de
    MIN_LOOP_S à MAX_LOOP_S.

    Le début de la boucle est cherché dans les MAX_INTRO_S premières secondes après le silence : une introduction plus
    douce que la suite (banc du 22/12 : 12 à 20 dB de moins) ne ressemble à aucune fin, on la saute. Pour chaque paire
    sur une grille de STEP_S, la fin de la boucle doit ressembler à son début (niveau sur 0,5 s, timbre sur 2 s), et la
    musique qui suit la coupe, celle qui fond dans le début, aussi (niveau et timbre sur 2 s)."""
    data = np.asarray(audio, dtype=np.float32)
    data = data if data.ndim == 2 else data[None, :]
    mono = data.mean(axis=0)
    if not np.all(np.isfinite(mono)):
        return None
    first = int(edge_silence(mono, sr, False) * sr)
    end = len(mono) - int(edge_silence(mono, sr, True) * sr)
    fade, win, step = int(XFADE_S * sr), int(SEAM_WINDOW_S * sr), int(STEP_S * sr)
    # Mesures précalculées sur la grille : avant et après chaque point.
    grid = np.arange(first + fade, end - fade + 1, step)
    if len(grid) == 0:
        return None
    before = np.array([db(rms(mono[p - win:p])) for p in grid])
    after = np.array([db(rms(mono[p:p + win])) for p in grid])
    after_fade = np.array([db(rms(mono[p:p + fade])) for p in grid])
    timbre_before = np.array([bands(mono[p - fade:p]) for p in grid])
    timbre_after = np.array([bands(mono[p:p + fade]) for p in grid])
    # Le début peut aussi être le premier son (sans les 2 s de mesure « avant », inutiles pour un début).
    starts = [i for i, p in enumerate(grid) if p - first <= MAX_INTRO_S * sr and after[i] >= SILENCE_DBFS]
    candidates = []
    for i in starts:
        lengths = grid - grid[i]
        cuts = np.nonzero((lengths >= MIN_LOOP_S * sr) & (lengths <= MAX_LOOP_S * sr)
                          & (before >= SILENCE_DBFS) & (after_fade >= SILENCE_DBFS))[0]
        if len(cuts) == 0:
            continue
        jump = np.abs(before[cuts] - after[i])
        similarity = timbre_before[cuts] @ timbre_after[i]
        jump_after = np.abs(after_fade[cuts] - after_fade[i])
        similarity_after = timbre_after[cuts] @ timbre_after[i]
        ok = ((np.maximum(jump, jump_after) <= JUMP_DB_MAX)
              & (np.minimum(similarity, similarity_after) >= SIMILARITY_MIN))
        score = similarity + similarity_after - (jump + jump_after) / 20
        candidates.extend((float(score[k]), int(grid[i]), int(grid[cuts[k]])) for k in np.nonzero(ok)[0])
    t = np.linspace(0, np.pi / 2, fade, endpoint=False, dtype=np.float32)
    # Les meilleures paires d'abord ; la première dont la boucle passe la vérification de la jointure est gardée.
    for _, start, cut in sorted(candidates, reverse=True)[:CANDIDATES]:
        loop = data[:, start:cut].copy()
        loop[:, :fade] = data[:, cut:cut + fade] * np.cos(t) + data[:, start:start + fade] * np.sin(t)
        metrics = junction(loop, sr)
        if seamless(metrics):
            return loop, {**metrics, "start_s": start / sr, "cut_s": cut / sr}
    return None


MIN_SONG_S = 30.0
SONG_FADE_S = 3.0


def make_song(audio, sr: int):
    """Chanson (lot 5) : pas de boucle. Les silences de bord sont retirés ; au-delà de MAX_LOOP_S (plafond des assets),
    la fin est fondue en SONG_FADE_S. Rend (chanson, {"duration_s", "start_s"}) ou None si le morceau est inutilisable
    (non fini, ou moins de MIN_SONG_S de son) : une autre graine."""
    data = np.asarray(audio, dtype=np.float32)
    data = data if data.ndim == 2 else data[None, :]
    mono = data.mean(axis=0)
    if not np.all(np.isfinite(mono)):
        return None
    first = int(edge_silence(mono, sr, False) * sr)
    end = len(mono) - int(edge_silence(mono, sr, True) * sr)
    if end - first < MIN_SONG_S * sr:
        return None
    song = data[:, first:min(end, first + int(MAX_LOOP_S * sr))].copy()
    if end - first > MAX_LOOP_S * sr:
        fade = int(SONG_FADE_S * sr)
        song[:, -fade:] *= np.linspace(1, 0, fade, dtype=np.float32)
    return song, {"duration_s": song.shape[1] / sr, "start_s": first / sr}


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
