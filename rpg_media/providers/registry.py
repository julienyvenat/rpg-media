import os

from .images import FakeImageProvider, GeminiImageProvider, OpenAIImageProvider, OpenRouterImageProvider
from .speech import FakeSpeechProvider, OpenAISpeechProvider


class ProviderRegistry(dict):
    """Approved model instances; keys remain stable when campaign defaults change."""
    def __init__(self, *args, image_models=(), default_image_model=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.image_models = tuple(image_models)
        self.default_image_model = default_image_model


def image_provider_key(model):
    return "openrouter-image:" + model


def configured_providers():
    models=tuple(dict.fromkeys(value.strip() for value in
        os.environ.get("MEDIA_OPENROUTER_FREE_IMAGE_MODELS", "").split(",") if value.strip()))
    default=os.environ.get("MEDIA_OPENROUTER_IMAGE_MODEL") or (models[0] if models else None)
    if default is not None and default not in models:
        raise ValueError("Default image model must be operator approved")
    providers=ProviderRegistry({"fake-image":FakeImageProvider(),"fake-speech":FakeSpeechProvider()},
                              image_models=models,default_image_model=default)
    key=os.environ.get("OPENROUTER_API_KEY")
    if key:
        for model in models:
            providers[image_provider_key(model)]=OpenRouterImageProvider(api_key=key,model=model)
    # Retained adapters for compatibility; image policy refuses paid selection.
    for name,provider,key_env,model_env in (
        ('openai-image',OpenAIImageProvider,'OPENAI_API_KEY','MEDIA_OPENAI_IMAGE_MODEL'),
        ('gemini-image',GeminiImageProvider,'GEMINI_API_KEY','MEDIA_GEMINI_IMAGE_MODEL')):
        key,model=os.environ.get(key_env),os.environ.get(model_env)
        if key and model:
            providers[name]=provider(api_key=key,model=model)
    key=os.environ.get('OPENAI_API_KEY')
    if key:
        providers['openai-speech']=OpenAISpeechProvider(api_key=key,model=os.environ.get('MEDIA_OPENAI_SPEECH_MODEL','tts-1'))
    return providers
