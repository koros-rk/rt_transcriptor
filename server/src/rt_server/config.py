"""Server settings (environment variables)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]          # rt_transcriptor/
PIPELINE_BIN = REPO / "pipeline" / ".venv" / "bin"   # created by `uv sync` in pipeline/


def _paths(v: str | None, default: list[Path]) -> list[Path]:
    if not v:
        return default
    return [Path(p).expanduser().resolve() for p in v.split(os.pathsep) if p.strip()]


@dataclass
class Settings:
    host: str = os.environ.get("RT_HOST", "127.0.0.1")
    port: int = int(os.environ.get("RT_PORT", "8765"))
    data_dir: Path = Path(os.environ.get("RT_DATA_DIR", Path.home() / ".local" / "share" / "rt-transcriptor")).expanduser()
    # pipeline CLIs (separate venv: the server never imports torch/mlx)
    transcribe_cmd: str = os.environ.get("RT_TRANSCRIBE_CMD", str(PIPELINE_BIN / "rt-transcribe"))
    apply_cmd: str = os.environ.get("RT_APPLY_CMD", str(PIPELINE_BIN / "rt-apply-edits"))
    # optional shared secret: Authorization: Bearer <key>  (or X-API-Key)
    api_key: str | None = os.environ.get("RT_API_KEY") or None
    # jobs from a local path are allowed only inside these folders (default: home)
    allowed_dirs: list[Path] = field(default_factory=lambda: _paths(os.environ.get("RT_ALLOWED_DIRS"), [Path.home()]))
    job_timeout_s: int = int(os.environ.get("RT_JOB_TIMEOUT", str(4 * 3600)))
    # extra Host names accepted besides the loopback ones (DNS-rebinding guard), comma-separated;
    # "*" accepts any Host (only sensible behind a reverse proxy that checks it)
    extra_hosts: list[str] = field(default_factory=lambda: [h.strip().lower() for h in
                                                            os.environ.get("RT_ALLOWED_HOSTS", "").split(",") if h.strip()])

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobs.sqlite"

    @property
    def allowed_hosts(self) -> set[str]:
        hosts = {"127.0.0.1", "localhost", "[::1]", *self.extra_hosts}
        if self.host not in ("0.0.0.0", "::", "127.0.0.1", "localhost", "::1"):
            hosts.add(f"[{self.host}]" if ":" in self.host else self.host)
        return hosts

    @property
    def base_url(self) -> str:
        # the mounted MCP tools call this server: a wildcard bind is reached over loopback,
        # an IPv6 literal needs brackets
        host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(self.host, self.host)
        host = f"[{host}]" if ":" in host else host
        return os.environ.get("RT_SERVER_URL", f"http://{host}:{self.port}")


settings = Settings()
