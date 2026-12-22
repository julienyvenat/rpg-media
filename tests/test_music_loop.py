"""CDC Musique générée en local, MG-8 : découpe et fondu de boucle du serveur GPU, vérifiés sur le signal."""
import io
from pathlib import Path
import sys
import wave

import pytest

np = pytest.importorskip("numpy")
sys.path.insert(0, str(Path(__file__).parents[1] / "docker" / "gpu-worker"))
from gpu_worker import loop  # noqa: E402

SR = 8000


def track(seconds=190.0, silence_start=1.5, fade=8.0, silence_end=3.0, seed=1):
    """Un morceau comme ceux du banc : un peu de silence au début, un accord pulsé à 120 bpm, un fondu puis un silence
    à la fin (stéréo)."""
    rng = np.random.default_rng(seed)
    t = np.arange(int(seconds * SR)) / SR
    chord = sum(np.sin(2 * np.pi * f * t) for f in (220.0, 277.2, 329.6, 440.0)) / 4
    pulse = 0.6 + 0.4 * (0.5 + 0.5 * np.cos(2 * np.pi * 2 * t))
    x = 0.5 * chord * pulse + rng.normal(0, 0.02, len(t))
    stop = seconds - silence_end
    envelope = np.clip((stop - t) / fade, 0, 1) * (t >= silence_start) * (t < stop)
    x = (x * envelope).astype(np.float32)
    return np.stack([x, 0.9 * x])


def test_raw_track_never_loops_cleanly():
    """Le morceau brut finit en fondu et en silence : rejoué tel quel, la jointure s'entend."""
    metrics = loop.junction(track(), SR)
    assert metrics["end_silence_s"] > loop.EDGE_SILENCE_MAX_S and not loop.seamless(metrics)


def test_loop_is_cut_after_two_minutes_and_its_junction_has_no_jump():
    result = loop.make_loop(track(), SR)
    assert result is not None
    looped, metrics = result
    seconds = looped.shape[1] / SR
    assert 120 <= seconds <= 180 and looped.shape[0] == 2
    assert metrics["start_s"] == pytest.approx(1.5, abs=0.06) and metrics["cut_s"] < 190 - 3 - 8 + 0.5
    # Jointure fin -> début : écart de niveau et de timbre sous les seuils, aucun silence de bord.
    junction = loop.junction(looped, SR)
    assert junction["jump_db"] <= 1.0 and junction["similarity"] >= 0.95
    assert junction["start_silence_s"] == 0 and junction["end_silence_s"] == 0
    # Le premier échantillon suit le dernier dans le morceau d'origine : pas plus qu'un pas ordinaire.
    assert junction["sample_step"] <= 1.0 and loop.seamless(junction)
    # Rejouée deux fois de suite, la boucle n'a aucun saut à la jointure, comparé au reste du signal.
    twice = np.concatenate([looped, looped], axis=1)
    steps = np.abs(np.diff(twice, axis=1)).max(axis=0)
    at_junction = steps[looped.shape[1] - 1]
    assert at_junction <= np.delete(steps, looped.shape[1] - 1).max()


def test_no_cut_point_when_the_end_does_not_sound_like_the_start():
    """Timbre qui change après 100 s : aucun point de coupe ne passe, la boucle est refusée (autre graine)."""
    x = track(fade=0.01, silence_end=0.0)
    rng = np.random.default_rng(3)
    t = np.arange(x.shape[1]) / SR
    later = t >= 100
    x[:, later] = (0.3 * np.sign(np.sin(2 * np.pi * 1700 * t[later])) + rng.normal(0, 0.2, later.sum())).astype(np.float32)
    assert loop.make_loop(x, SR) is None


def test_non_finite_or_too_short_audio_is_refused():
    assert loop.make_loop(np.full((2, SR * 150), np.nan, dtype=np.float32), SR) is None
    assert loop.make_loop(track(seconds=100.0), SR) is None


def test_loop_is_written_as_16_bit_wav():
    looped, _ = loop.make_loop(track(), SR)
    data = loop.wav(looped, SR)
    with wave.open(io.BytesIO(data)) as audio:
        assert (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) == (2, 2, SR)
        assert audio.getnframes() == looped.shape[1]


def test_loop_stays_under_the_asset_size_cap():
    """160 s au plus : en WAV 32 kHz stéréo 16 bits, sous les 20 Mio d'un asset de rpg-media."""
    assert loop.MAX_LOOP_S * loop.SAMPLE_RATE * 2 * 2 + 44 <= 20 * 1024 * 1024
    looped, metrics = loop.make_loop(track(seconds=200.0), SR)
    assert looped.shape[1] / SR <= loop.MAX_LOOP_S and metrics["cut_s"] - metrics["start_s"] <= loop.MAX_LOOP_S


def test_music_process_resamples_to_32_khz():
    pytest.importorskip("scipy")
    from gpu_worker import music
    audio, sr = music.resampled(np.zeros((2, 48000 * 3), dtype=np.float32), 48000)
    assert sr == 32000 and audio.shape == (2, 96000)
    assert music.resampled(audio, 32000)[1] == 32000
