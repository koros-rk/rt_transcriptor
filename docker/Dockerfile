# syntax=docker/dockerfile:1.7
# rt-transcriptor as a Linux container: pipeline + HTTP/MCP server + llama.cpp for the "model" mode.
#
#   GPU=rocm  AMD, validated (torch 2.15.0+rocm7.14 from the repo lock; host needs only the amdgpu driver)
#   GPU=cuda  NVIDIA, wired but not validated (torch 2.15.0+cu132; host needs the NVIDIA container toolkit)
#   GPU=cpu   no GPU (slow)
#   GFX       AMD target, e.g. gfx1101 (RX 7800 XT): only its ROCm kernels stay in the image and
#             llama.cpp is compiled for it. Find yours with `rocminfo | grep -m1 gfx` (or amd-smi).
#
# Build and run through docker/compose.yaml (see docs/operations.md, "Docker"). Linux hosts only:
# macOS runs natively (MLX does not run in a container); Windows / WSL2 is not supported.

ARG GPU=rocm
ARG GFX=gfx1101
ARG UBUNTU=ubuntu:24.04
# keep in sync with LLAMA_CPP_BUILD (pipeline/src/rt_pipeline/config.py) and scripts/install-linux.sh
ARG LLAMA_TAG=b13024
ARG LLAMA_COMMIT=2ed8d0971bdc7b488dd58d21fd6ce1a0dc2b5737
ARG ROCM_SDK=7.14.1

# ------------------------------------------------------------------ llama.cpp sources (pinned commit)
FROM ${UBUNTU} AS llama-src
ARG LLAMA_TAG LLAMA_COMMIT
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates git \
 && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 --branch "${LLAMA_TAG}" https://github.com/ggml-org/llama.cpp /src \
 && test "$(git -C /src rev-parse HEAD)" = "${LLAMA_COMMIT}"

# ------------------------------------------------------------------ llama.cpp: HIP build (AMD)
# Against rocm-sdk-devel of the same ROCm release as torch, so llama-server uses the HIP runtime,
# rocBLAS and hipBLAS that the pipeline venv already ships (the prebuilt ROCm 10.0 release
# assets do not match the ROCm 7.14 runtime).
FROM ${UBUNTU} AS llama-rocm
ARG GFX ROCM_SDK
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates cmake ninja-build build-essential python3 python3-venv libnuma1 libelf1t64 libdrm2 libdrm-amdgpu1 libatomic1 \
 && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /sdk && /sdk/bin/pip install --no-cache-dir \
      --index-url https://download.pytorch.org/whl/rocm7.14 \
      "rocm-sdk-core==${ROCM_SDK}" "rocm-sdk-libraries==${ROCM_SDK}" "rocm-sdk-devel==${ROCM_SDK}" "rocm-sdk-device-${GFX}==${ROCM_SDK}" \
 && /sdk/bin/rocm-sdk init
COPY --from=llama-src /src /src
RUN ROCM="$(/sdk/bin/rocm-sdk path --root)" \
 && export ROCM_PATH="$ROCM" HIP_PATH="$ROCM" HIP_PLATFORM=amd PATH="$ROCM/bin:$ROCM/llvm/bin:$PATH" \
 && cmake -S /src -B /build -G Ninja -DCMAKE_BUILD_TYPE=Release \
      -DCMAKE_HIP_COMPILER="$ROCM/llvm/bin/clang" -DCMAKE_PREFIX_PATH="$ROCM" \
      -DGGML_HIP=ON -DGPU_TARGETS="${GFX}" -DAMDGPU_TARGETS="${GFX}" \
      -DBUILD_SHARED_LIBS=OFF -DLLAMA_CURL=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF \
 && cmake --build /build --target llama-server -j"$(nproc)" \
 && install -D /build/bin/llama-server /out/llama-server

# ------------------------------------------------------------------ llama.cpp: CUDA build (NVIDIA)
FROM nvidia/cuda:13.2.1-devel-ubuntu24.04 AS llama-cuda
RUN apt-get update && apt-get install -y --no-install-recommends cmake ninja-build \
 && rm -rf /var/lib/apt/lists/*
COPY --from=llama-src /src /src
# 75..120: Turing to Blackwell; cuBLAS is loaded at run time from the venv (nvidia-cublas wheel)
RUN cmake -S /src -B /build -G Ninja -DCMAKE_BUILD_TYPE=Release -DGGML_CUDA=ON \
      -DCMAKE_CUDA_ARCHITECTURES="75;80;86;89;90;120" \
      -DBUILD_SHARED_LIBS=OFF -DLLAMA_CURL=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF \
 && cmake --build /build --target llama-server -j"$(nproc)" \
 && install -D /build/bin/llama-server /out/llama-server

# ------------------------------------------------------------------ llama.cpp: CPU build
FROM ${UBUNTU} AS llama-cpu
RUN apt-get update && apt-get install -y --no-install-recommends cmake ninja-build build-essential \
 && rm -rf /var/lib/apt/lists/*
COPY --from=llama-src /src /src
RUN cmake -S /src -B /build -G Ninja -DCMAKE_BUILD_TYPE=Release \
      -DBUILD_SHARED_LIBS=OFF -DLLAMA_CURL=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF \
 && cmake --build /build --target llama-server -j"$(nproc)" \
 && install -D /build/bin/llama-server /out/llama-server

FROM llama-${GPU} AS llama

# ------------------------------------------------------------------ runtime image
FROM ${UBUNTU}
ARG GPU GFX
# libatomic1 libnuma1 libelf1t64 libdrm*: needed by the pip ROCm runtime (ImportError otherwise)
# libc6-dev: MIOpen compiles kernels at run time (hipRTC) and needs the libc headers; without
#            them diarization silently falls back to the CPU and Parakeet fails
# socat: publishes the loopback-only server port (see entrypoint.sh)
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates curl ffmpeg socat \
      libatomic1 libnuma1 libelf1t64 libdrm2 libdrm-amdgpu1 libgomp1 libc6-dev \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.11.28 /uv /uvx /usr/local/bin/

ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1 UV_NO_CACHE=1
WORKDIR /opt/rt
COPY pipeline/pyproject.toml pipeline/uv.lock pipeline/.python-version pipeline/
COPY pipeline/src pipeline/src
# one layer: sync with the GPU extra, then drop the ROCm kernels of every other GPU family
# (~25 x ~200 MB) so they never land in an image layer
RUN set -eux; cd pipeline; \
    case "$GPU" in rocm|cuda) extra="--extra $GPU";; cpu) extra="";; *) echo "GPU must be rocm|cuda|cpu"; exit 1;; esac; \
    uv sync --locked --no-dev $extra --managed-python -p 3.13; \
    if [ "$GPU" = rocm ]; then \
      other=$(uv pip list --python .venv/bin/python --format freeze | sed -n 's/^\(rocm-sdk-device-gfx[0-9a-z]*\)==.*/\1/p' | grep -vx "rocm-sdk-device-${GFX}" || true); \
      uv pip list --python .venv/bin/python --format freeze | grep -q "^rocm-sdk-device-${GFX}==" || { echo "no ROCm kernels for ${GFX} in the lock"; exit 1; }; \
      [ -z "$other" ] || uv pip uninstall --python .venv/bin/python $other; \
    fi
COPY server server
RUN cd server && uv sync --locked --no-dev --managed-python -p 3.13

COPY --from=llama /out/llama-server /opt/llama/bin/llama-server
COPY docker/llama-server.sh /opt/llama/llama-server
COPY docker/entrypoint.sh /usr/local/bin/rt-entrypoint
RUN chmod 0755 /opt/llama/llama-server /usr/local/bin/rt-entrypoint \
 && mkdir -p /models /data /work && chmod 0777 /models /data /work

# volumes: /models = HF cache + Whisper checkpoint + GGUF + diarization cache, /data = jobs DB and
# job folders (RT_DATA_DIR), /work = the user's files (the only folder jobs may read from)
ENV RT_GPU=${GPU} RT_GFX=${GFX} \
    PATH=/opt/rt/pipeline/.venv/bin:/opt/rt/server/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin \
    HOME=/data/home XDG_CONFIG_HOME=/data/config \
    HF_HOME=/models/hf RT_CACHE_DIR=/models/rt-cache \
    RT_DATA_DIR=/data RT_ALLOWED_DIRS=/work RT_HOST=127.0.0.1 RT_PORT=8765 \
    RT_LLAMA_SERVER=/opt/llama/llama-server \
    HF_HUB_DISABLE_PROGRESS_BARS=1 PYTHONUNBUFFERED=1
VOLUME ["/models", "/data", "/work"]
EXPOSE 8766
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s CMD curl -sf http://127.0.0.1:8765/health >/dev/null || exit 1
ENTRYPOINT ["rt-entrypoint"]
CMD ["serve"]
