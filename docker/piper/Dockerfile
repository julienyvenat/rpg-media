# Piper TTS HTTP server (piper-tts, GPL-3.0) for rpg-media's free default voice.
# Separate process and image: rpg-media only calls POST /synthesize over the private network.
FROM python:3.12-slim
ARG PIPER_VERSION=1.8.0
ARG PIPER_VOICE=fr_FR-siwis-medium
ARG RPG_UID=10002
RUN pip install --no-cache-dir "piper-tts[http]==${PIPER_VERSION}" \
    && useradd --uid "${RPG_UID}" --create-home piper \
    && mkdir -p /voices \
    && python -m piper.download_voices --data-dir /voices "${PIPER_VOICE}" \
    && chown -R piper /voices
USER piper
ENV PIPER_VOICE=${PIPER_VOICE}
EXPOSE 5000
# --cuda requires onnxruntime-gpu and the NVIDIA runtime (GTX 1080 host); CPU synthesis already runs faster than real time.
CMD ["sh", "-c", "exec python -m piper.http_server --host 0.0.0.0 --port 5000 --data-dir /voices -m \"$PIPER_VOICE\""]
