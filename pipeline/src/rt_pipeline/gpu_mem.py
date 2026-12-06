"""Device-wide GPU memory in use (all processes): amdgpu sysfs, nvidia-smi; None if unknown.

Used for peak-VRAM reporting of out-of-process runtimes (llama-server) and for the eval's
VRAM gate, where torch's own counters miss memory held by other processes.
"""

from __future__ import annotations

import glob
import shutil
import subprocess
import threading


def vram_used_bytes() -> int | None:
    vals = []
    for f in glob.glob("/sys/class/drm/card*/device/mem_info_vram_used"):
        try:
            vals.append(int(open(f, encoding="utf-8").read().strip()))
        except (OSError, ValueError):
            pass
    if vals:
        return max(vals)
    smi = shutil.which("nvidia-smi")
    if smi:
        try:
            out = subprocess.run([smi, "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                                 capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5).stdout.split()
            return max(int(x) for x in out) * 2**20 if out else None
        except (OSError, ValueError, subprocess.SubprocessError):
            return None
    return None


class PeakSampler:
    """Background thread keeping the maximum of vram_used_bytes() (every `every` seconds); the
    first reading is the baseline (other processes, desktop), peak_gb() is the rise above it."""

    def __init__(self, every: float = 0.5, read=vram_used_bytes):
        self.read, self.every, self.peak, self.base = read, every, 0, None
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._loop, daemon=True, name="vram-sampler")

    def start(self) -> "PeakSampler":
        self._t.start()
        return self

    def _loop(self) -> None:
        while True:
            v = self.read()
            if v is None:
                return  # no source on this machine
            if self.base is None:
                self.base = v
            self.peak = max(self.peak, v)
            if self._stop.wait(self.every):
                return

    def stop(self) -> None:
        self._stop.set()

    def peak_gb(self) -> float:
        return round(max(0, self.peak - (self.base or 0)) / 2**30, 2)
