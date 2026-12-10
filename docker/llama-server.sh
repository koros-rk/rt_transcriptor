#!/bin/sh
# llama-server with the GPU runtime libraries of the pipeline venv (HIP / rocBLAS / hipBLAS from the
# pip ROCm packages, or cuBLAS from the nvidia-* wheels). Only for this process: torch in the
# pipeline finds its own libraries and must not see a changed LD_LIBRARY_PATH.
SP=$(echo /opt/rt/pipeline/.venv/lib/python3.*/site-packages)
LIBS=$(find "$SP" -maxdepth 4 -type d -name lib \( -path "*/_rocm_sdk_*" -o -path "*/nvidia/*" \) 2>/dev/null | tr '\n' ':')
LD_LIBRARY_PATH="${LIBS}${LD_LIBRARY_PATH:-}" exec /opt/llama/bin/llama-server "$@"
