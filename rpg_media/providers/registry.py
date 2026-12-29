from decimal import Decimal
import os

from .images import CloudflareImageProvider, FakeImageProvider, GeminiImageProvider, OpenAIImageProvider, OpenRouterImageProvider
from .speech import FakeSpeechProvider, OpenAISpeechProvider
from .piper_speech import DEFAULT_VOICE, PiperSpeechProvider
from .transcription import FakeTranscriber, LocalSessionTranscriber, LocalTranscriber, OpenRouterTranscriber
from .animation import FakeAnimationProvider
from .local_gpu import LocalAnimationProvider, LocalCutout, LocalImageProvider, LocalMusicProvider, LocalSpeechProvider, LocalWallDetector
from .music import FakeMusicProvider
from .openrouter_speech import OpenRouterSpeechProvider
from .sound_banks import CatalogSoundBank, FakeSoundBank, FreesoundBank, SoundBanks


class ProviderRegistry(dict):
    """Approved model instances; keys remain stable when campaign defaults change."""
    def __init__(self, *args, image_models=(), default_image_model=None, speech_models=(), default_speech_model=None,
                 live_speech_provider="piper-speech", **kwargs):
        super().__init__(*args, **kwargs)
        # Live narration (table voice): Piper unless the operator explicitly chose the paid OpenAI option.
        self.live_speech_provider = live_speech_provider
        self.image_models = tuple(image_models)
        self.default_image_model = default_image_model
        self.speech_models = tuple(speech_models)
        self.default_speech_model = default_speech_model


def image_provider_key(model):
    return "openrouter-image:" + model


def speech_provider_key(model):
    return "openrouter-speech:" + model


def configured_providers():
    models=tuple(dict.fromkeys(value.strip() for value in
        os.environ.get("MEDIA_OPENROUTER_FREE_IMAGE_MODELS", "").split(",") if value.strip()))
    default=os.environ.get("MEDIA_OPENROUTER_IMAGE_MODEL") or (models[0] if models else None)
    if default is not None and default not in models:
        raise ValueError("Default image model must be operator approved")
    speech_models = tuple(dict.fromkeys(value.strip() for value in os.environ.get('MEDIA_OPENROUTER_FREE_SPEECH_MODELS', '').split(',') if value.strip()))
    speech_default = os.environ.get('MEDIA_OPENROUTER_SPEECH_MODEL') or (speech_models[0] if speech_models else None)
    if speech_default is not None and speech_default not in speech_models:
        raise ValueError('Default speech model must be operator approved')
    live = os.environ.get("MEDIA_LIVE_SPEECH_PROVIDER", "piper-speech")
    if live not in ("piper-speech", "openai-speech", "fake-speech"):
        raise ValueError("Invalid live speech provider")
    providers=ProviderRegistry({"fake-image":FakeImageProvider(),"fake-speech":FakeSpeechProvider(),
                               "fake-sound-bank":FakeSoundBank(),"fake-music":FakeMusicProvider(),
                               "fake-animation":FakeAnimationProvider()},
                              image_models=models,default_image_model=default, speech_models=speech_models,default_speech_model=speech_default,
                              live_speech_provider=live)
    piper = os.environ.get("MEDIA_PIPER_URL")
    if piper:
        voices = tuple(v.strip() for v in os.environ.get("MEDIA_PIPER_VOICES", "").split(",") if v.strip())
        providers["piper-speech"] = PiperSpeechProvider(url=piper, voice=os.environ.get("MEDIA_PIPER_VOICE", DEFAULT_VOICE),
            voices=voices, timeout=float(os.environ.get("MEDIA_PIPER_TIMEOUT", "30")))
    # Dedicated GTX 1080 server (identité des PNJ): NPC voices and portraits at no cost, preferred by `default`.
    gpu = os.environ.get("MEDIA_LOCAL_GPU_URL")
    if gpu:
        timeout = float(os.environ.get("MEDIA_LOCAL_GPU_TIMEOUT", "600"))
        providers["local-speech"] = LocalSpeechProvider(url=gpu, timeout=timeout)
        providers["local-image"] = LocalImageProvider(url=gpu, timeout=timeout)
        # Musique générée (lot 1) : un morceau prend chargement compris environ 1 min, plus une seconde graine au besoin.
        providers["local-music"] = LocalMusicProvider(url=gpu, timeout=float(os.environ.get("MEDIA_LOCAL_GPU_MUSIC_TIMEOUT", "1800")))
        # Portrait animé (ID-14) : environ 12 s de calcul par seconde de réplique, chargement compris.
        providers["local-animation"] = LocalAnimationProvider(url=gpu, timeout=float(os.environ.get("MEDIA_LOCAL_GPU_ANIMATION_TIMEOUT", "1800")))
    # Portraits FLUX.2 klein (YVE-495) : offre gratuite de Cloudflare Workers AI, préférée par `default` tant que le
    # quota de neurons du jour le permet (10 000 par jour, remis à zéro à 00:00 UTC).
    account, token = os.environ.get("CLOUDFLARE_ACCOUNT_ID"), os.environ.get("CLOUDFLARE_API_TOKEN")
    if account and token:
        providers["cloudflare-image"] = CloudflareImageProvider(account_id=account, api_token=token,
            daily_neurons=int(os.environ.get("MEDIA_CLOUDFLARE_DAILY_NEURONS", "10000")))
    # Paid option (VOX-5): off unless enabled explicitly; MEDIA_BUDGET_EUR (default 0) still bounds every call.
    enabled = os.environ.get("MEDIA_OPENAI_SPEECH_ENABLED", "false")
    if enabled not in ("true", "false"):
        raise ValueError("Invalid OpenAI speech setting")
    if enabled == "true" and os.environ.get("OPENAI_API_KEY"):
        providers["openai-speech"] = OpenAISpeechProvider(api_key=os.environ["OPENAI_API_KEY"],
            model=os.environ.get("MEDIA_OPENAI_SPEECH_MODEL", "tts-1"))
    key=os.environ.get("OPENROUTER_API_KEY")
    if key:
        for model in models:
            providers[image_provider_key(model)]=OpenRouterImageProvider(api_key=key,model=model)
        for model in speech_models:
            providers[speech_provider_key(model)] = OpenRouterSpeechProvider(api_key=key,model=model)
    # Sound banks (PS-4): the operator's catalog first (local), then Freesound; `default` picks them in this order.
    banks = []
    catalog = os.environ.get("MEDIA_SOUND_CATALOG_DIR")
    if catalog:
        banks.append(CatalogSoundBank(catalog))
    freesound = os.environ.get("FREESOUND_API_KEY")
    if freesound:
        banks.append(FreesoundBank(api_key=freesound))
    if banks:
        providers["sound-banks"] = SoundBanks(banks)
    # Retained adapters for compatibility; image policy refuses paid selection.
    for name,provider,key_env,model_env in (
        ('openai-image',OpenAIImageProvider,'OPENAI_API_KEY','MEDIA_OPENAI_IMAGE_MODEL'),
        ('gemini-image',GeminiImageProvider,'GEMINI_API_KEY','MEDIA_GEMINI_IMAGE_MODEL')):
        key,model=os.environ.get(key_env),os.environ.get(model_env)
        if key and model:
            providers[name]=provider(api_key=key,model=model)
    return providers


def local_wall_detector():
    """Détection des murs (CDC Murs, lot 2) sur le PC de calcul local seulement ; None sans MEDIA_LOCAL_GPU_URL."""
    gpu = os.environ.get("MEDIA_LOCAL_GPU_URL")
    if not gpu:
        return None
    return LocalWallDetector(url=gpu, timeout=float(os.environ.get("MEDIA_LOCAL_GPU_TIMEOUT", "600")))


def transcriber_from_env():
    """Saisie vocale (lot 1) : Whisper du PC de calcul local si MEDIA_LOCAL_GPU_URL est donné, ou le faux
    (`MEDIA_TRANSCRIPTION_PROVIDER=fake`, tests et démo sans PC ; `fake-saturated`, carte toujours occupée, pour le
    secours du lot 3) ; None sinon (`transcription_unavailable`)."""
    choice = os.environ.get("MEDIA_TRANSCRIPTION_PROVIDER", "local")
    if choice not in ("local", "fake", "fake-saturated"):
        raise ValueError("Invalid transcription provider")
    if choice != "local":
        return FakeTranscriber(saturated=choice == "fake-saturated")
    gpu = os.environ.get("MEDIA_LOCAL_GPU_URL")
    if not gpu:
        return None
    return LocalTranscriber(url=gpu, timeout=float(os.environ.get("MEDIA_TRANSCRIPTION_TIMEOUT", "4")))


def session_transcriber_from_env():
    """Transcription de séance (lot 5) : même choix que la saisie vocale, Whisper du PC ou le faux ; None sinon (les
    séances fermées attendent un PC)."""
    choice = os.environ.get("MEDIA_TRANSCRIPTION_PROVIDER", "local")
    if choice not in ("local", "fake", "fake-saturated"):
        raise ValueError("Invalid transcription provider")
    if choice != "local":
        return FakeTranscriber(saturated=choice == "fake-saturated")
    gpu = os.environ.get("MEDIA_LOCAL_GPU_URL")
    return LocalSessionTranscriber(url=gpu) if gpu else None


def external_transcriber_from_env():
    """Saisie vocale (lot 3, SV-5) : secours OpenRouter avec la clé du joueur, s'il l'a accepté (`openrouter`, défaut) ;
    `fake` pour la démo sans clé ; `off` pour s'en passer."""
    choice = os.environ.get("MEDIA_TRANSCRIPTION_EXTERNAL", "openrouter")
    if choice not in ("openrouter", "fake", "off"):
        raise ValueError("Invalid external transcription setting")
    if choice == "off":
        return None
    if choice == "fake":
        return FakeTranscriber(external=True)
    return OpenRouterTranscriber(
        model=os.environ.get("MEDIA_TRANSCRIPTION_EXTERNAL_MODEL", "openai/whisper-large-v3-turbo"),
        estimate_usd=Decimal(os.environ.get("MEDIA_TRANSCRIPTION_EXTERNAL_ESTIMATE_USD", "0.01")),
        timeout=float(os.environ.get("MEDIA_TRANSCRIPTION_EXTERNAL_TIMEOUT", "10")))


def local_cutout():
    """Jeton détouré d'un portrait (CDC identité des PNJ, ID-12) sur le PC de calcul local seulement ; None sans
    MEDIA_LOCAL_GPU_URL."""
    gpu = os.environ.get("MEDIA_LOCAL_GPU_URL")
    if not gpu:
        return None
    return LocalCutout(url=gpu, timeout=float(os.environ.get("MEDIA_LOCAL_GPU_TIMEOUT", "600")))
