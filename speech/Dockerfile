# Subtitle Translator Web — optional speech worker (v1.4.1, Advanced Speech Verification).
#
# whisper.cpp built from source at a pinned release commit, CPU only, plus the
# worker program (src/subtitle_web/speech/worker.py, standard library only).
# The model is NOT part of the image: it is provisioned once with
# speech/provision-model.sh and mounted read-only (docs/deployment.md §14g).
#
# Build from the repository root (the context needs src/):
#   docker build -f speech/Dockerfile -t subtitle-translator-speech:v1.4.1 .
#
# GGML_NATIVE=ON is the research configuration: the binary is tuned for the
# CPU of the machine that builds it. Build it on the host that runs it (the
# Mac Mini, Apple M1, arm64); it may not run on an older CPU.

ARG PYTHON_IMAGE=python:3.12-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

# ---------------------------------------------------------------- build stage
FROM ${PYTHON_IMAGE} AS build
ARG WHISPER_VERSION=v1.9.6
ARG WHISPER_COMMIT=96ec4d9823e9d0211944172da35f9f29134af990
RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential cmake git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
WORKDIR /src
RUN git clone --depth 1 --branch "${WHISPER_VERSION}" https://github.com/ggml-org/whisper.cpp.git \
    && test "$(git -C whisper.cpp rev-parse HEAD)" = "${WHISPER_COMMIT}"
WORKDIR /src/whisper.cpp
RUN cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF \
        -DGGML_NATIVE=ON -DGGML_OPENMP=ON -DWHISPER_BUILD_TESTS=OFF \
        -DWHISPER_BUILD_SERVER=OFF -DWHISPER_SDL2=OFF -DWHISPER_CURL=OFF \
    && cmake --build build -j 4 --target whisper-cli \
    && mkdir -p /out \
    && cp build/bin/whisper-cli LICENSE /out/ \
    && printf '%s\n' "${WHISPER_COMMIT}" > /out/COMMIT

# -------------------------------------------------------------- runtime stage
FROM ${PYTHON_IMAGE} AS runtime
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 \
    && rm -rf /var/lib/apt/lists/*
ARG APP_UID=1000
ARG APP_GID=1000
RUN groupadd --gid "${APP_GID}" speech \
    && useradd --uid "${APP_UID}" --gid speech --no-create-home --home-dir /nonexistent \
        --shell /usr/sbin/nologin speech \
    && mkdir -p /spool /models \
    && chown speech:speech /spool
COPY --from=build /out/ /opt/whisper/
COPY src/subtitle_web/speech/worker.py /opt/speech/worker.py
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    ST_SPEECH_SPOOL=/spool \
    ST_SPEECH_MODEL=/models/ggml-base.bin \
    ST_SPEECH_WHISPER=/opt/whisper/whisper-cli
USER speech
WORKDIR /spool
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["python3", "-I", "/opt/speech/worker.py", "--check"]
STOPSIGNAL SIGTERM
CMD ["python3", "-I", "/opt/speech/worker.py"]
