# Serveur GPU local de rpg-media (identité des PNJ, lot 1) pour la GTX 1080 (Pascal, sm_61).
# Même base que le banc rpg-platform/bench/gpu : les roues PyTorch cu126 couvrent encore Pascal, pas les cu128.
FROM nvidia/cuda:12.6.3-cudnn-runtime-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/cache/huggingface \
    U2NET_HOME=/cache/u2net \
    CT2_CUDA_ALLOCATOR=cuda_malloc_async
# CT2_CUDA_ALLOCATOR : même allocateur que le banc de cohabitation du 26/12, où Whisper int8 tenait à côté de SD 1.5
# (l'ancien modèle d'image).

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-pip git sox libsox-fmt-all libsndfile1 ffmpeg libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt constraints.txt /worker/
# Deux couches : torch (~1,5 Go) reste en cache si l'installation suivante échoue.
RUN pip3 install --index-url https://download.pytorch.org/whl/cu126 torch==2.7.1 torchaudio==2.7.1 torchvision==0.22.1
# Trois dépendances pur Python de Fish Speech publiées seulement en source (pour hydra-core et descript-audiotools) :
# installées avant, le reste en roues uniquement, sans aucune compilation.
RUN pip3 install antlr4-python3-runtime==4.9.3 argbind==0.3.9 randomname==0.2.1
RUN pip3 install --only-binary=:all: -c /worker/constraints.txt -r /worker/requirements.txt
# Fish Speech S1-mini (clonage des répliques) : code figé au commit du banc d'identité du 26/12, sans ses dépendances
# (ni interface web, ni entraînement, ni pyaudio qui se compile). Poids CC-BY-NC-SA 4.0 : usage privé seulement.
# Posé sur le chemin du Python des voix par un .pth, comme le ferait `pip install -e` : le pip 22.0 d'Ubuntu 22.04 refuse
# l'installation éditable de son pyproject, et fish_speech veut son dossier source (pyrootutils cherche .project-root).
ARG FISH_COMMIT=d3df50503b36314a964f66cac1af1e19e95bcfa3
RUN git clone -q https://github.com/fishaudio/fish-speech /opt/fish-speech \
    && git -C /opt/fish-speech checkout -q $FISH_COMMIT \
    && echo /opt/fish-speech > "$(python3 -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')/fish-speech.pth" \
    && python3 -c "import fish_speech.inference_engine"

# Musique générée (CDC Musique générée en local, lot 1) : ACE-Step 1.5 demande Python 3.11 ou plus et d'autres versions
# de transformers et diffusers que les voix. Il tourne dans un processus à part (gpu_worker/music.py), avec son propre
# Python 3.12 (uv) et ses dépendances, comme l'image du banc (rpg-platform bench/gpu/Dockerfile.music).
ENV UV_PYTHON_INSTALL_DIR=/opt/python
RUN pip3 install uv==0.14.0 && uv venv --python 3.12 /opt/music
RUN uv pip install --python /opt/music/bin/python --index-url https://download.pytorch.org/whl/cu126 \
    torch==2.7.1 torchaudio==2.7.1 torchvision==0.22.1
COPY requirements-music.txt constraints-music.txt /worker/
RUN uv pip install --python /opt/music/bin/python --only-binary :all: -c /worker/constraints-music.txt \
    -r /worker/requirements-music.txt
# Code d'ACE-Step 1.5 figé (même commit que le banc) ; nano-vllm est vendu dans son dépôt.
ARG ACESTEP_COMMIT=2e59c9d00d62c86ddb3d3b779203a20663f001f7
RUN git clone -q https://github.com/ace-step/ACE-Step-1.5 /opt/ace-step \
    && git -C /opt/ace-step checkout -q $ACESTEP_COMMIT \
    && uv pip install --python /opt/music/bin/python --no-deps -e /opt/ace-step \
       -e /opt/ace-step/acestep/third_parts/nano-vllm

# Portrait animé (CDC identité des PNJ v1.2, ID-14) : LivePortrait tourne lui aussi dans un processus à part
# (gpu_worker/animate.py), avec son Python 3.12 et les dépendances de l'image du banc d'identité (rpg-platform
# bench/gpu/Dockerfile.liveportrait) ; ses poids (~500 Mo) vont dans le volume du cache, par un lien.
RUN uv venv --python 3.12 /opt/liveportrait-env \
    && uv pip install --python /opt/liveportrait-env/bin/python --index-url https://download.pytorch.org/whl/cu126 \
       torch==2.7.1 torchvision==0.22.1
COPY requirements-liveportrait.txt constraints-liveportrait.txt /worker/
RUN uv pip install --python /opt/liveportrait-env/bin/python --only-binary :all: -c /worker/constraints-liveportrait.txt \
    -r /worker/requirements-liveportrait.txt
ARG LIVEPORTRAIT_COMMIT=9b294b3d0536135442ea73cb01e6cb3ca7029dd3
RUN git clone -q https://github.com/KwaiVGI/LivePortrait /opt/liveportrait \
    && git -C /opt/liveportrait checkout -q $LIVEPORTRAIT_COMMIT \
    && rm -rf /opt/liveportrait/pretrained_weights \
    && ln -s /cache/liveportrait /opt/liveportrait/pretrained_weights

# Portraits et images FLUX.2 klein 4B (YVE-495) : ComfyUI v0.49.3, même commit et mêmes versions que le banc des
# portraits gratuits du 28/12 (rpg-platform bench/gpu/Dockerfile.comfy), dans son propre Python 3.12 ; le serveur le lance
# en processus à part (gpu_worker/flux.py). Poids dans le volume du cache, par des liens.
RUN uv venv --python 3.12 /opt/comfy-env \
    && uv pip install --python /opt/comfy-env/bin/python --index-url https://download.pytorch.org/whl/cu126 \
       torch==2.7.1 torchaudio==2.7.1 torchvision==0.22.1
ARG COMFY_COMMIT=a75193d3fb7218b5bc53d8be6f2542a6cbcc5def
RUN git clone -q https://github.com/comfyanonymous/ComfyUI /opt/comfyui \
    && git -C /opt/comfyui checkout -q $COMFY_COMMIT
COPY constraints-comfy.txt /worker/
RUN uv pip install --python /opt/comfy-env/bin/python --only-binary :all: -c /worker/constraints-comfy.txt \
    -r /opt/comfyui/requirements.txt
# comfy-kitchen initialise triton à l'import, qui compile un module C : sans compilateur, ComfyUI s'arrêtait au
# démarrage (banc). Triton ne gère pas Pascal ; sans lui, comfy-kitchen garde ses autres moteurs.
RUN uv pip uninstall --python /opt/comfy-env/bin/python triton

COPY gpu_worker /worker/gpu_worker
WORKDIR /worker
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/health',timeout=4)"]
CMD ["uvicorn", "gpu_worker.backend:app", "--factory", "--host", "0.0.0.0", "--port", "8090"]
