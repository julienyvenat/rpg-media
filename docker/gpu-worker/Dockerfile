# Serveur GPU local de rpg-media (identité des PNJ, lot 1) pour la GTX 1080 (Pascal, sm_61).
# Même base que le banc rpg-platform/bench/gpu : les roues PyTorch cu126 couvrent encore Pascal, pas les cu128.
FROM nvidia/cuda:12.6.3-cudnn-runtime-ubuntu22.04

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    HF_HOME=/cache/huggingface \
    U2NET_HOME=/cache/u2net

RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 python3-pip sox libsox-fmt-all libsndfile1 ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt constraints.txt /worker/
# Deux couches : torch (~1,5 Go) reste en cache si l'installation suivante échoue.
RUN pip3 install --index-url https://download.pytorch.org/whl/cu126 torch==2.7.1 torchaudio==2.7.1 torchvision==0.22.1
# Roues uniquement : aucune compilation de paquet source dans l'image.
RUN pip3 install --only-binary=:all: -c /worker/constraints.txt -r /worker/requirements.txt

COPY gpu_worker /worker/gpu_worker
WORKDIR /worker
EXPOSE 8090
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 CMD ["python3", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8090/health',timeout=4)"]
CMD ["uvicorn", "gpu_worker.backend:app", "--factory", "--host", "0.0.0.0", "--port", "8090"]
