FROM python:3.10-slim AS builder
ENV PIP_NO_CACHE_DIR=1
WORKDIR /build
COPY pyproject.toml README.md ./
COPY rpg_media ./rpg_media
RUN python -m pip wheel --wheel-dir /wheels .

# Bibliothèque libre de droits (docs/library.md) : téléchargée et vérifiée par sha256 dans sa propre étape, gardée en
# cache tant que le manifeste ne change pas.
FROM python:3.10-slim AS library
COPY rpg_media/library/library.json rpg_media/library/fetch.py /library-src/
RUN python /library-src/fetch.py /library-src/library.json /library

FROM python:3.10-slim AS runtime
ARG RPG_UID=10001
ARG RPG_GID=10001
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    MEDIA_DATA_DIR=/var/media MEDIA_DATABASE_URL=sqlite:////var/media/media.sqlite \
    MEDIA_LIBRARY_DIR=/opt/rpg-media/library
COPY --from=library /library /opt/rpg-media/library
COPY --from=builder /wheels /wheels
# rpg-kit: vendored wheel pinned by sha256, installed by exact path (never resolved by name).
COPY vendor/rpg_kit-0.1.1-py3-none-any.whl /vendor/
RUN echo "1cba45d139ae7a4abb571dd66b20755260de1303f5260f0f0e3c799684e835b1  /vendor/rpg_kit-0.1.1-py3-none-any.whl" | sha256sum -c - \
    && python -m pip install --no-index --find-links=/wheels rpg-media \
    && python -m pip install --no-index --no-deps --force-reinstall /vendor/rpg_kit-0.1.1-py3-none-any.whl \
    && python -c "import shutil; shutil.rmtree('/wheels'); shutil.rmtree('/vendor')" \
    && groupadd --gid ${RPG_GID} rpg \
    && useradd --create-home --uid ${RPG_UID} --gid ${RPG_GID} rpg \
    && mkdir -p /var/media && chown rpg:rpg /var/media
WORKDIR /app
USER rpg
EXPOSE 8000
VOLUME ["/var/media"]
ARG RPG_VERSION=
ENV RPG_VERSION=$RPG_VERSION
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --retries=3 CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz',timeout=4)"]
CMD ["rpg-media", "serve", "--host", "0.0.0.0", "--port", "8000"]
