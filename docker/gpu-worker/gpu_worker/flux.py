"""Portraits FLUX.2 klein 4B distillé, poids fp8, dans ComfyUI (YVE-495, décision de Julien du 29/12/2026).

Même recette et mêmes poids que le banc des portraits gratuits du 28/12 (rpg-platform bench/gpu/gpubench/portrait_config.py,
cas `portraits-flux2-klein-fp8`) : 59 s par portrait encodeur compris, 6,4 Go de VRAM au pic sur la GTX 1080. ComfyUI
tourne dans un processus à part, avec son propre Python 3.12 (comme la musique et LivePortrait), tant que le modèle
d'image est le modèle résident ; il s'arrête quand la carte passe à la voix ou à la musique.
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import signal
import subprocess
import tempfile
import time
import urllib.error
import urllib.request

LOG = logging.getLogger("gpu_worker")
COMFY_PYTHON = os.environ.get("GPU_COMFY_PYTHON", "/opt/comfy-env/bin/python")
COMFY_HOME = os.environ.get("GPU_COMFY_HOME", "/opt/comfyui")
COMFY_PORT = int(os.environ.get("GPU_COMFY_PORT", "8188"))
# Démarrage de ComfyUI (quelques secondes) et calcul d'un portrait (chargement des poids compris : 70 s au banc).
START_TIMEOUT = float(os.environ.get("GPU_COMFY_START_TIMEOUT", "300"))
# Sous le délai de rpg-media (MEDIA_LOCAL_GPU_TIMEOUT, 600 s) : un calcul abandonné par le client ne garde pas la carte.
IMAGE_TIMEOUT = float(os.environ.get("GPU_IMAGE_TIMEOUT", "540"))
# Poids déjà téléchargés par le banc (volume rpg-gpu-bench_hf-cache, lu seulement), sinon le cache du serveur.
BENCH_HUB = os.environ.get("GPU_BENCH_HF_HUB", "/bench-cache/huggingface/hub")
STEPS = 4  # modèle distillé

# Révisions figées le 28/12/2026 (banc). Apache 2.0 : poids et code, usage commercial permis.
WEIGHTS = (
    ("diffusion_models", "black-forest-labs/FLUX.2-klein-4b-fp8", "flux-2-klein-4b-fp8.safetensors",
     "5b4408e59397a4a37ccb46afe426d8ed86379441"),
    # Qwen3 4B en fp8 : ComfyUI garde le format du fichier pour l'encodeur de FLUX.2.
    ("text_encoders", "Comfy-Org/Z-Image-Turbo", "split_files/text_encoders/qwen_3_4b_fp8_mixed.safetensors",
     "6fc90a3b1b653e935a0d175e260736de25b84df5"),
    ("vae", "Comfy-Org/Flux-2-Klein-4B", "split_files/vae/flux2-vae.safetensors",
     "5b3abca5c0dc1ecd4eaf3340868d09063fc1c965"),
)
MODEL = WEIGHTS[0][1]


def workflow(prompt: str, width: int, height: int, seed: int, prefix: str) -> dict:
    """Recette ComfyUI (format API) du banc, d'après le modèle officiel « Text to Image » de FLUX.2 klein distillé."""
    return {
        "1": {"class_type": "UNETLoader", "inputs": {"unet_name": Path(WEIGHTS[0][2]).name, "weight_dtype": "default"}},
        "2": {"class_type": "CLIPLoader", "inputs": {"clip_name": Path(WEIGHTS[1][2]).name, "type": "flux2",
                                                     "device": "default"}},
        "3": {"class_type": "VAELoader", "inputs": {"vae_name": Path(WEIGHTS[2][2]).name}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {"clip": ["2", 0], "text": prompt}},
        "5": {"class_type": "ConditioningZeroOut", "inputs": {"conditioning": ["4", 0]}},
        "6": {"class_type": "EmptyFlux2LatentImage", "inputs": {"width": width, "height": height, "batch_size": 1}},
        "7": {"class_type": "Flux2Scheduler", "inputs": {"steps": STEPS, "width": width, "height": height}},
        "8": {"class_type": "KSamplerSelect", "inputs": {"sampler_name": "euler"}},
        "9": {"class_type": "RandomNoise", "inputs": {"noise_seed": seed}},
        "10": {"class_type": "CFGGuider", "inputs": {"model": ["1", 0], "positive": ["4", 0], "negative": ["5", 0],
                                                     "cfg": 1.0}},
        "11": {"class_type": "SamplerCustomAdvanced",
               "inputs": {"noise": ["9", 0], "guider": ["10", 0], "sampler": ["8", 0], "sigmas": ["7", 0],
                          "latent_image": ["6", 0]}},
        "12": {"class_type": "VAEDecode", "inputs": {"samples": ["11", 0], "vae": ["3", 0]}},
        "13": {"class_type": "SaveImage", "inputs": {"images": ["12", 0], "filename_prefix": prefix}},
    }


def link_weights(home: Path, download=None) -> None:
    """Lie chaque poids dans le dossier des modèles de ComfyUI : celui du banc s'il est là, sinon un téléchargement."""
    if download is None:
        from huggingface_hub import hf_hub_download as download
    for folder, repo, filename, revision in WEIGHTS:
        try:
            weights = download(repo, filename, revision=revision, cache_dir=BENCH_HUB, local_files_only=True)
        except Exception:
            weights = download(repo, filename, revision=revision)
        link = home / "models" / folder / Path(filename).name
        link.parent.mkdir(parents=True, exist_ok=True)
        link.unlink(missing_ok=True)
        link.symlink_to(weights)


class ComfyServer:
    """Serveur ComfyUI local (127.0.0.1), une recette à la fois ; fp8 stocké, calcul en fp32 choisi par ComfyUI (Pascal)."""

    def __init__(self, *, python: str = COMFY_PYTHON, home: str = COMFY_HOME, port: int = COMFY_PORT, download=None):
        self.home, self.url = Path(home), f"http://127.0.0.1:{port}"
        link_weights(self.home, download)
        self.folder = tempfile.TemporaryDirectory()
        output, inputs = Path(self.folder.name) / "sortie", Path(self.folder.name) / "entree"
        output.mkdir()
        inputs.mkdir()
        self.output, self.log, self.process = output, Path(self.folder.name) / "comfyui.log", None
        # Cache classique : un même prompt ne réencode pas son texte. Groupe de processus à part : tué en entier. Sa
        # sortie va dans un fichier temporaire (un tuyau plein le bloquerait), lu seulement pour nommer une exception.
        try:
            log = self.log.open("w")
            self.process = subprocess.Popen(
                # Sans métadonnées : ComfyUI écrirait la recette, prompt compris, dans le PNG.
                [python, "main.py", "--listen", "127.0.0.1", "--port", str(port), "--cache-classic", "--disable-auto-launch",
                 "--disable-metadata",
                 "--output-directory", str(output), "--input-directory", str(inputs), "--database-url", "sqlite:///:memory:"],
                cwd=self.home, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        except BaseException:
            self.folder.cleanup()
            raise
        finally:
            log.close()
        deadline = time.monotonic() + START_TIMEOUT
        while True:
            if self.process.poll() is not None:
                LOG.error("comfyui did not start (code %s, %s)", self.process.returncode,
                          exception_name(self.log.read_text(errors="replace")))
                self.stop()
                raise RuntimeError("comfyui did not start")
            try:
                urllib.request.urlopen(self.url + "/system_stats", timeout=5).read()
                if self.process.poll() is None:  # pas un ComfyUI orphelin qui tiendrait encore le port
                    break
            except OSError:
                if time.monotonic() > deadline:
                    self.stop()
                    raise RuntimeError("comfyui did not start") from None
                time.sleep(1)

    def alive(self) -> bool:
        return self.process.poll() is None

    def image(self, prompt: str, width: int, height: int, seed: int) -> bytes:
        try:
            return self.draw(prompt, width, height, seed)
        except BaseException:
            if not self.alive():
                self.stop()  # mort en cours de calcul : le backend le relancera au portrait suivant
            raise

    def draw(self, prompt: str, width: int, height: int, seed: int) -> bytes:
        prefix = f"portrait-{seed}-{time.monotonic_ns()}"
        body = json.dumps({"prompt": workflow(prompt, width, height, seed, prefix)}).encode()
        request = urllib.request.Request(self.url + "/prompt", data=body, headers={"Content-Type": "application/json"})
        try:
            prompt_id = json.loads(urllib.request.urlopen(request, timeout=30).read())["prompt_id"]
        except urllib.error.HTTPError:
            raise RuntimeError("comfyui refused the workflow") from None
        deadline = time.monotonic() + IMAGE_TIMEOUT
        while True:
            history = json.loads(urllib.request.urlopen(f"{self.url}/history/{prompt_id}", timeout=30).read())
            entry = history.get(prompt_id) or {}
            status = entry.get("status") or {}
            if status.get("completed"):
                break
            if status.get("status_str") == "error":
                # Seulement le type de l'exception (un manque de mémoire reste reconnaissable), jamais son message.
                kinds = [m[1].get("exception_type") for m in status.get("messages", []) if m[0] == "execution_error"]
                LOG.error("comfyui failed (%s)", ", ".join(str(k) for k in kinds) or "unknown")
                raise RuntimeError("comfyui failed")
            if self.process.poll() is not None:
                raise RuntimeError("comfyui did not finish")
            if time.monotonic() > deadline:
                self.stop()  # le calcul abandonné ne garde pas la carte
                raise RuntimeError("comfyui did not finish")
            time.sleep(0.5)
        picture = next(item for node in entry["outputs"].values() for item in node.get("images", []))
        path = self.output / picture.get("subfolder", "") / picture["filename"]
        try:
            return path.read_bytes()
        finally:
            path.unlink(missing_ok=True)

    def stop(self) -> None:
        """Rend la carte : ComfyUI et ses enfants sont arrêtés, puis tués s'ils traînent."""
        if self.process is not None and self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
                self.process.wait(timeout=30)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait()
            except ProcessLookupError:
                pass
        self.folder.cleanup()


def exception_name(stderr: str) -> str:
    from .backend import exception_name as name

    return name(stderr)
