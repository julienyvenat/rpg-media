import os

from .images import FakeImageProvider, GeminiImageProvider, OpenAIImageProvider, OpenRouterImageProvider
from .speech import FakeSpeechProvider, OpenAISpeechProvider


def configured_providers():
    providers={"fake-image":FakeImageProvider(),"fake-speech":FakeSpeechProvider()}
    for name,provider,key_env,model_env in (
        ('openrouter-image',OpenRouterImageProvider,'OPENROUTER_API_KEY','MEDIA_OPENROUTER_IMAGE_MODEL'),
        ('openai-image',OpenAIImageProvider,'OPENAI_API_KEY','MEDIA_OPENAI_IMAGE_MODEL'),
        ('gemini-image',GeminiImageProvider,'GEMINI_API_KEY','MEDIA_GEMINI_IMAGE_MODEL')):
        key,model=os.environ.get(key_env),os.environ.get(model_env)
        if key and model:
            providers[name]=provider(api_key=key,model=model)
    key=os.environ.get('OPENAI_API_KEY')
    if key:
        providers['openai-speech']=OpenAISpeechProvider(api_key=key,model=os.environ.get('MEDIA_OPENAI_SPEECH_MODEL','tts-1'))
    return providers
