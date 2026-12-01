"""Models retained by the GTX 1080 bench (27/11/2026), all in fp32: fp16 is slow on Pascal and degraded the voices.

Only one model is resident: switching from voice to image (or design to clone) unloads the previous one first.
"""
from __future__ import annotations

import gc
import io
import os
import tempfile

MODELS = {
    "design": os.environ.get("GPU_DESIGN_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"),
    "clone": os.environ.get("GPU_CLONE_MODEL", "Qwen/Qwen3-TTS-12Hz-1.7B-Base"),
    "image": os.environ.get("GPU_IMAGE_MODEL", "stable-diffusion-v1-5/stable-diffusion-v1-5"),
}
LANGUAGES = {"fr": "French", "en": "English"}
STEPS = int(os.environ.get("GPU_IMAGE_STEPS", "25"))
NEGATIVE_PROMPT = "blurry, deformed, extra fingers, extra heads, text, watermark, lowres"


class GpuBackend:
    def __init__(self):
        self.kind, self.model = None, None

    def models(self):
        return {**MODELS, "loaded": self.kind}

    def load(self, kind):
        if self.kind == kind:
            return self.model
        import torch

        self.kind, self.model = None, None
        gc.collect()
        torch.cuda.empty_cache()
        if kind == "image":
            from diffusers import StableDiffusionPipeline

            pipe = StableDiffusionPipeline.from_pretrained(MODELS["image"], torch_dtype=torch.float32, variant="fp16",
                                                           use_safetensors=True, safety_checker=None,
                                                           requires_safety_checker=False)
            pipe.to("cuda")
            pipe.enable_vae_slicing()
            model = pipe
        else:
            from qwen_tts import Qwen3TTSModel

            model = Qwen3TTSModel.from_pretrained(MODELS[kind], device_map="cuda:0", dtype=torch.float32)
        self.kind, self.model = kind, model
        return model

    @staticmethod
    def seed(seed):
        import torch

        torch.manual_seed(seed)
        return torch.Generator(device="cpu").manual_seed(seed)

    @staticmethod
    def wav(samples, rate):
        import soundfile

        output = io.BytesIO()
        soundfile.write(output, samples, rate, format="WAV", subtype="PCM_16")
        return output.getvalue()

    def design(self, text, lang, description, seed):
        model = self.load("design")
        self.seed(seed)
        wavs, rate = model.generate_voice_design(text=text, language=LANGUAGES[lang], instruct=description)
        return self.wav(wavs[0], rate)

    def clone(self, text, lang, reference, reference_text, seed):
        model = self.load("clone")
        with tempfile.NamedTemporaryFile(suffix=".wav") as file:
            file.write(reference)
            file.flush()
            prompt = model.create_voice_clone_prompt(ref_audio=file.name, ref_text=reference_text, x_vector_only_mode=False)
        self.seed(seed)
        wavs, rate = model.generate_voice_clone(text=text, language=LANGUAGES[lang], voice_clone_prompt=prompt)
        return self.wav(wavs[0], rate)

    def image(self, prompt, width, height, seed):
        from PIL import Image

        pipe = self.load("image")
        # SD 1.5 is trained at 512 px: drawing at half size avoids duplicated heads, then a plain upscale.
        picture = pipe(prompt=prompt, negative_prompt=NEGATIVE_PROMPT, width=width // 2, height=height // 2,
                       num_inference_steps=STEPS, generator=self.seed(seed)).images[0]
        picture = picture.resize((width, height), Image.LANCZOS)
        output = io.BytesIO()
        picture.save(output, format="PNG")
        return output.getvalue()


def app():
    """Entry point for uvicorn (`gpu_worker.backend:app`, factory)."""
    from .app import create_app

    return create_app(GpuBackend())
