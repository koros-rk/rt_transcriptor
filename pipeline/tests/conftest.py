"""Offline unit tests: no models, no network, no GPU (fake whisper module, fake llama-server)."""

import os

os.environ.setdefault("HF_HUB_OFFLINE", "1")
