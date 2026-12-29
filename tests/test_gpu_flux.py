"""YVE-495, lot 2 : portraits FLUX.2 klein 4B fp8 dans un processus ComfyUI du serveur GPU, à la place de SD 1.5."""
import io
from pathlib import Path
import socket
import sys
import textwrap
import types

from PIL import Image
import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "docker" / "gpu-worker"))
from gpu_worker import flux  # noqa: E402
from gpu_worker.backend import GpuBackend  # noqa: E402

# Faux ComfyUI : mêmes routes que le vrai (/system_stats, /prompt, /history/<id>), PNG de la taille du latent.
FAKE_COMFY = textwrap.dedent('''
    import argparse, json, http.server, sys
    from pathlib import Path
    from PIL import Image
    p = argparse.ArgumentParser()
    for flag in ("--listen", "--port", "--output-directory", "--input-directory", "--database-url"):
        p.add_argument(flag)
    for flag in ("--cache-classic", "--disable-auto-launch", "--disable-metadata"):
        p.add_argument(flag, action="store_true")
    args = p.parse_args()
    if not (args.cache_classic and args.disable_metadata):
        sys.exit("cache classique et PNG sans métadonnées attendus")
    Path("calls.txt").open("a").write(" ".join(sys.argv[1:]) + "\\n")
    history = {}
    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass
        def reply(self, data):
            body = json.dumps(data).encode()
            self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)
        def do_GET(self):
            if self.path == "/system_stats":
                return self.reply({"system": {}})
            self.reply(history)
        def do_POST(self):
            recipe = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["prompt"]
            ident = str(len(history) + 1)
            Path("recipes.jsonl").open("a").write(json.dumps(recipe) + "\\n")
            if recipe["4"]["inputs"]["text"] == "BOOM SECRET":
                history[ident] = {"status": {"status_str": "error", "messages": [["execution_error",
                    {"exception_type": "torch.OutOfMemoryError", "exception_message": "BOOM SECRET"}]]}}
            else:
                latent = recipe["6"]["inputs"]
                name = recipe["13"]["inputs"]["filename_prefix"] + "_00001_.png"
                Image.new("RGB", (latent["width"], latent["height"]), (10, 20, 30)).save(Path(args.output_directory) / name)
                history[ident] = {"status": {"completed": True},
                                  "outputs": {"13": {"images": [{"filename": name, "subfolder": "", "type": "output"}]}}}
            self.reply({"prompt_id": ident})
    http.server.HTTPServer(("127.0.0.1", int(args.port)), Handler).serve_forever()
''')


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def fake_download(cache):
    calls = []

    def download(repo, filename, revision, cache_dir=None, local_files_only=False):
        calls.append((repo, filename, revision, cache_dir, local_files_only))
        if local_files_only and cache_dir == flux.BENCH_HUB:
            raise FileNotFoundError(filename)  # pas de cache du banc sur ce PC
        path = cache / repo / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"weights")
        return str(path)
    return download, calls


@pytest.fixture
def comfy(tmp_path):
    home = tmp_path / "comfyui"
    home.mkdir()
    (home / "main.py").write_text(FAKE_COMFY)
    download, calls = fake_download(tmp_path / "hf")
    return types.SimpleNamespace(home=home, calls=calls, server=lambda: flux.ComfyServer(
        python=sys.executable, home=str(home), port=free_port(), download=download))


def test_workflow_is_the_bench_recipe():
    recipe = flux.workflow("grumpy dwarf", 1024, 1024, 11, "portrait")
    assert recipe["1"]["inputs"]["unet_name"] == "flux-2-klein-4b-fp8.safetensors"
    assert recipe["2"]["inputs"] == {"clip_name": "qwen_3_4b_fp8_mixed.safetensors", "type": "flux2", "device": "default"}
    assert recipe["3"]["inputs"]["vae_name"] == "flux2-vae.safetensors"
    assert recipe["4"]["inputs"]["text"] == "grumpy dwarf" and recipe["9"]["inputs"]["noise_seed"] == 11
    assert recipe["6"]["inputs"] == {"width": 1024, "height": 1024, "batch_size": 1}
    assert recipe["7"]["inputs"] == {"steps": 4, "width": 1024, "height": 1024}
    assert recipe["10"]["inputs"]["cfg"] == 1.0 and recipe["8"]["inputs"]["sampler_name"] == "euler"


def test_weights_come_from_the_bench_cache_or_are_downloaded(tmp_path):
    download, calls = fake_download(tmp_path / "hf")
    flux.link_weights(tmp_path / "comfyui", download)
    links = {p.relative_to(tmp_path / "comfyui").as_posix(): p.resolve() for p in (tmp_path / "comfyui").rglob("*.safetensors")}
    assert set(links) == {"models/diffusion_models/flux-2-klein-4b-fp8.safetensors",
                          "models/text_encoders/qwen_3_4b_fp8_mixed.safetensors", "models/vae/flux2-vae.safetensors"}
    # Chaque poids : d'abord le cache du banc, lu seulement, puis le téléchargement à la révision figée du banc.
    assert calls[0] == ("black-forest-labs/FLUX.2-klein-4b-fp8", "flux-2-klein-4b-fp8.safetensors",
                        "5b4408e59397a4a37ccb46afe426d8ed86379441", flux.BENCH_HUB, True)
    assert calls[1] == calls[0][:3] + (None, False) and len(calls) == 6


def test_comfy_server_draws_at_the_requested_size_then_stops(comfy):
    server = comfy.server()
    try:
        picture = server.image("grumpy dwarf", 1536, 1024, 7)
        with Image.open(io.BytesIO(picture)) as image:
            assert image.format == "PNG" and image.size == (1536, 1024)
        assert list(server.output.iterdir()) == []  # rien ne reste sur le disque du PC
        assert "--cache-classic" in (comfy.home / "calls.txt").read_text()
    finally:
        server.stop()
    assert server.process.poll() is not None


def test_comfy_failure_names_the_exception_but_never_the_prompt(comfy, caplog):
    server = comfy.server()
    try:
        with pytest.raises(RuntimeError) as error:
            server.image("BOOM SECRET", 1024, 1024, 1)
    finally:
        server.stop()
    assert "SECRET" not in str(error.value) and "SECRET" not in caplog.text
    assert "torch.OutOfMemoryError" in caplog.text


def test_comfy_that_does_not_start_is_reported(tmp_path, caplog):
    (tmp_path / "main.py").write_text("import sys\nraise SystemExit('Traceback\\nValueError: SECRET prompt')")
    download, _ = fake_download(tmp_path / "hf")
    with pytest.raises(RuntimeError, match="comfyui did not start"):
        flux.ComfyServer(python=sys.executable, home=str(tmp_path), port=free_port(), download=download)
    assert "ValueError" in caplog.text and "SECRET" not in caplog.text


def test_comfy_killed_between_portraits_is_restarted(comfy, monkeypatch):
    """Tué (mémoire vive pleine…) : le portrait suivant relance ComfyUI au lieu d'échouer jusqu'au prochain déchargement."""
    import os
    import signal
    real = flux.ComfyServer
    monkeypatch.setattr(flux, "ComfyServer", lambda: real(python=sys.executable, home=str(comfy.home), port=free_port(),
                                                          download=fake_download(comfy.home.parent / "hf")[0]))
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(cuda=types.SimpleNamespace(empty_cache=lambda: None)))
    backend = GpuBackend()
    try:
        backend.image("dwarf", 1024, 1024, 1)
        first = backend.model
        os.killpg(first.process.pid, signal.SIGKILL)
        first.process.wait()
        assert backend.image("dwarf", 1024, 1024, 2).startswith(b"\x89PNG") and backend.model is not first
    finally:
        backend.unload()


def test_backend_keeps_comfy_between_images_and_stops_it_for_the_voice(monkeypatch):
    events = []

    class Server:
        def __init__(self):
            events.append("start")

        def alive(self):
            return True

        def image(self, prompt, width, height, seed):
            events.append(("image", prompt, width, height, seed))
            return b"\x89PNG"

        def stop(self):
            events.append("stop")

    monkeypatch.setattr(flux, "ComfyServer", Server)
    monkeypatch.setitem(sys.modules, "torch", types.SimpleNamespace(cuda=types.SimpleNamespace(empty_cache=lambda: None)))
    backend = GpuBackend()
    assert backend.models()["image"] == "black-forest-labs/FLUX.2-klein-4b-fp8"
    assert backend.image("dwarf", 1024, 1024, 3) == b"\x89PNG"
    backend.image("thief", 1024, 1536, 4)
    assert events == ["start", ("image", "dwarf", 1024, 1024, 3), ("image", "thief", 1024, 1536, 4)]
    backend.unload()  # musique ou animation : ComfyUI rend la carte
    assert events[-1] == "stop" and backend.kind is None
