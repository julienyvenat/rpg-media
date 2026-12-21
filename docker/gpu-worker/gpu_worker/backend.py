"""Models retained by the GTX 1080 bench (27/11/2026), all in fp32: fp16 is slow on Pascal and degraded the voices.

Only one voice or image model is resident: switching from voice to image (or design to clone) unloads the previous one
first. M-LSD (map walls, 6 MB) stays loaded beside it.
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
    # M-LSD (détecteur de segments, Apache 2.0) : murs proposés sur une carte, CDC Murs lot 2.
    "walls": os.environ.get("GPU_WALLS_MODEL", "lllyasviel/Annotators/mlsd_large_512_fp32.pth"),
    # Jeton détouré d'un portrait confirmé (ID-12) : rembg, modèle IS-Net (Apache 2.0), sur le processeur.
    "cutout": os.environ.get("GPU_CUTOUT_MODEL", "isnet-general-use"),
}
LANGUAGES = {"fr": "French", "en": "English"}
STEPS = int(os.environ.get("GPU_IMAGE_STEPS", "25"))
TILE, STRIDE = 512, 448  # M-LSD lit 512 px : la carte est lue par tuiles à sa résolution, qui se chevauchent
NEGATIVE_PROMPT = "blurry, deformed, extra fingers, extra heads, text, watermark, lowres"


class GpuBackend:
    def __init__(self):
        self.kind, self.model = None, None
        self.walls_model = None  # M-LSD (6 Mo) reste chargé à côté du modèle de voix ou d'image : rien à recharger
        self.cutout_session = None  # rembg (180 Mo, processeur) : chargé au premier jeton, puis gardé

    def models(self):
        return {**MODELS, "loaded": self.kind}

    def load_walls(self):
        if self.walls_model is None:
            import torch
            from controlnet_aux.mlsd.models.mbv2_mlsd_large import MobileV2_MLSD_Large
            from huggingface_hub import hf_hub_download

            repository, filename = MODELS["walls"].rsplit("/", 1)
            model = MobileV2_MLSD_Large()
            model.load_state_dict(torch.load(hf_hub_download(repository, filename), map_location="cpu"), strict=True)
            self.walls_model = model.to("cuda").eval()
        return self.walls_model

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

    def walls(self, picture):
        """Segments [x0, y0, x1, y1] en pixels de l'image (PNG, 2048 px de côté au plus, préparée par rpg-media)."""
        import numpy as np
        import torch
        from controlnet_aux.mlsd.utils import pred_lines
        from PIL import Image

        model = self.load_walls()
        pixels = np.array(Image.open(io.BytesIO(picture)).convert("RGB"))
        height, width = pixels.shape[:2]
        lines = []
        with torch.no_grad():
            for x, y in tiles(width, height):
                tile = np.ascontiguousarray(pixels[y:y + TILE, x:x + TILE])
                try:
                    found = pred_lines(tile, model, [TILE, TILE], 0.1, 10.0)
                except IndexError:  # aucun segment dans la tuile
                    continue
                lines.extend([float(a) + x, float(b) + y, float(c) + x, float(d) + y] for a, b, c, d in found)
        return lines


    def cutout(self, picture):
        """Portrait sans fond (PNG RGBA, même taille) ; sur le processeur, la carte reste au modèle de voix ou d'image."""
        from PIL import Image
        from rembg import new_session, remove

        if self.cutout_session is None:
            self.cutout_session = new_session(MODELS["cutout"], providers=["CPUExecutionProvider"])
        with Image.open(io.BytesIO(picture)) as source:
            result = remove(source.convert("RGB"), session=self.cutout_session)
        output = io.BytesIO()
        result.convert("RGBA").save(output, format="PNG")
        return output.getvalue()


def tiles(width, height):
    """Coins des tuiles qui couvrent l'image ; la dernière de chaque rangée colle au bord."""
    def starts(size):
        if size <= TILE:
            return [0]
        return sorted({*range(0, size - TILE, STRIDE), size - TILE})
    return [(x, y) for y in starts(height) for x in starts(width)]


def app():
    """Entry point for uvicorn (`gpu_worker.backend:app`, factory)."""
    from .app import create_app

    return create_app(GpuBackend())
