import os

from .images import FakeImageProvider, GeminiImageProvider, OpenAIImageProvider, OpenRouterImageProvider
from .speech import FakeSpeechProvider
from .openrouter_speech import OpenRouterSpeechProvider


class ProviderRegistry(dict):
    """Approved model instances; keys remain stable when campaign defaults change."""
    def __init__(self, *args, image_models=(), default_image_model=None, speech_models=(), default_speech_model=None, **kwargs):
        super().__init__(*args, **kwargs)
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
    providers=ProviderRegistry({"fake-image":FakeImageProvider(),"fake-speech":FakeSpeechProvider()},
                              image_models=models,default_image_model=default, speech_models=speech_models,default_speech_model=speech_default)
    key=os.environ.get("OPENROUTER_API_KEY")
    if key:
        for model in models:
            providers[image_provider_key(model)]=OpenRouterImageProvider(api_key=key,model=model)
        for model in speech_models:
            providers[speech_provider_key(model)] = OpenRouterSpeechProvider(api_key=key,model=model)
    # Retained adapters for compatibility; image policy refuses paid selection.
    for name,provider,key_env,model_env in (
        ('openai-image',OpenAIImageProvider,'OPENAI_API_KEY','MEDIA_OPENAI_IMAGE_MODEL'),
        ('gemini-image',GeminiImageProvider,'GEMINI_API_KEY','MEDIA_GEMINI_IMAGE_MODEL')):
        key,model=os.environ.get(key_env),os.environ.get(model_env)
        if key and model:
            providers[name]=provider(api_key=key,model=model)
    return providers
