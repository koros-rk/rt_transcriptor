"""llama.cpp `llama-server` as the local LLM of the "model" finishing mode (Linux / Windows).

The server is a child process on 127.0.0.1 with a random port and API key, in the pipeline's
process group (a job cancel kills it with the pipeline); its log goes to the job log (stderr).
Generation is greedy and deterministic (temperature 0, top_k 1, seed 0) with Qwen3.5 thinking
switched off, so local_edit.py (prompt, guard) is the same code as on the mac.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Iterator

from ..config import GGUF_MODELS, LLAMA_CPP_BUILD, LLAMA_CPP_DIR
from ..gpu_mem import PeakSampler
from ..util import log

_NL = re.compile(r"(?<=\n)")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _die_with_parent():  # Linux: the server must not outlive a SIGKILLed pipeline
    try:
        import ctypes
        import signal
        ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)  # PR_SET_PDEATHSIG
    except Exception:  # noqa: BLE001
        pass


def server_exe() -> str:
    """RT_LLAMA_SERVER, else the pinned build fetched by the installer, else PATH."""
    exe = "llama-server.exe" if sys.platform == "win32" else "llama-server"
    for cand in (os.environ.get("RT_LLAMA_SERVER"), LLAMA_CPP_DIR / LLAMA_CPP_BUILD / exe, shutil.which(exe)):
        if cand and Path(cand).is_file():
            return str(cand)
    raise FileNotFoundError(f"llama-server ({LLAMA_CPP_BUILD}) not found: run the installer or set RT_LLAMA_SERVER")


def gguf_path(repo: str) -> str:
    """Local path of a pinned GGUF file (downloaded once at the pinned commit)."""
    from huggingface_hub import hf_hub_download
    rev, fname = GGUF_MODELS[repo]
    return hf_hub_download(repo, fname, revision=rev)


class LlamaServer:
    def __init__(self, model: str, exe: str, ctx: int = 8192, ngl: int = 999, timeout: float = 600):
        self.port, self.key = _free_port(), secrets.token_hex(24)  # hex: never starts with "-" (read as a flag)
        self.url = f"http://127.0.0.1:{self.port}"
        # the key goes through a 0600 file, not argv (other local users can read /proc/*/cmdline)
        fd, self.key_file = tempfile.mkstemp(prefix="rt-llama-", suffix=".key")
        with os.fdopen(fd, "w") as f:
            f.write(self.key + "\n")
        cmd = [exe, "-m", model, "--host", "127.0.0.1", "--port", str(self.port), "--api-key-file", self.key_file,
               "-c", str(ctx), "--parallel", "1", "-ngl", str(ngl), "--jinja", "--reasoning-budget", "0",
               "--no-webui"]
        log(f"llama-server: {Path(model).name} (port {self.port})")
        self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=sys.stderr, stderr=sys.stderr,
                                     preexec_fn=_die_with_parent if sys.platform.startswith("linux") else None)
        atexit.register(self.stop)
        try:
            self._wait_ready(timeout)
        finally:
            try:
                Path(self.key_file).unlink(missing_ok=True)  # read once at startup
            except OSError:  # Windows: still open by the server; removed at exit instead
                atexit.register(lambda f=self.key_file: Path(f).unlink(missing_ok=True))

    def _wait_ready(self, timeout: float) -> None:
        t_end = time.time() + timeout
        while time.time() < t_end:
            if self.proc.poll() is not None:
                raise RuntimeError(f"llama-server exited with code {self.proc.returncode} while loading")
            try:
                with self.request("GET", "/health", timeout=5) as r:
                    if r.status == 200:
                        return
            except (urllib.error.URLError, OSError):
                pass  # 503 while loading, or not listening yet
            time.sleep(0.5)
        self.stop()
        raise TimeoutError(f"llama-server not ready after {timeout:.0f}s")

    def request(self, method: str, path: str, body: dict | None = None, timeout: float = 600):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method,
                                     headers={"Authorization": f"Bearer {self.key}",
                                              "Content-Type": "application/json"})
        return urllib.request.urlopen(req, timeout=timeout)

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


class LlamaCppLLM:
    """LocalLLM over llama-server: chat_prompt / stream / peak_memory_gb."""

    def __init__(self, repo: str, model_path: str | None = None, exe: str | None = None, ctx: int = 8192,
                 sampler: PeakSampler | None = None):
        self.repo = repo
        self.sampler = (sampler or PeakSampler()).start()
        try:
            self.server = LlamaServer(model_path or gguf_path(repo), exe or server_exe(), ctx=ctx)
        except BaseException:
            self.sampler.stop()
            raise
        self.last_tokens = 0

    def chat_prompt(self, user_text: str) -> str:
        body = {"messages": [{"role": "user", "content": user_text}],
                "chat_template_kwargs": {"enable_thinking": False}}
        with self.server.request("POST", "/apply-template", body) as r:
            return json.loads(r.read())["prompt"]

    def stream(self, prompt: str, max_tokens: int) -> Iterator[str]:
        """Greedy generation; pieces are re-split so that every newline ends a piece (local_edit
        checks `piece.endswith("\\n")` for its repeated-line stop). Closing the generator early
        closes the connection, which stops generation on the server."""
        body = {"prompt": prompt, "n_predict": max_tokens, "temperature": 0, "top_k": 1, "seed": 0,
                "cache_prompt": True, "stream": True}
        self.last_tokens = 0
        r = self.server.request("POST", "/completion", body)
        try:
            for raw in r:
                line = raw.decode("utf-8").strip()
                if not line.startswith("data:"):
                    continue
                ev = json.loads(line[5:])
                for piece in _NL.split(ev.get("content") or ""):
                    if piece:
                        yield piece
                if ev.get("stop"):
                    self.last_tokens = int(ev.get("tokens_predicted") or 0)
                    break
        finally:
            r.close()

    def peak_memory_gb(self) -> float:
        return self.sampler.peak_gb()

    def close(self) -> None:
        self.sampler.stop()
        self.server.stop()

    def __del__(self):
        try:
            self.close()
        except Exception:  # noqa: BLE001
            pass
