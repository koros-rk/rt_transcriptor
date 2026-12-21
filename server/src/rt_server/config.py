"""Server settings (environment variables)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .pathmap import PathMap, PathMapError
from .terms import TermsError, clean as clean_terms

# Supported: macOS (Apple Silicon) and Linux, native or in a Linux container.
REPO = Path(__file__).resolve().parents[3]          # rt_transcriptor/
# RT_PIPELINE: where the models run. "local" = the pipeline on this machine; "modal" = the same
# pipeline on a Modal GPU (remote/, deploy/modal/app.py), this machine needs no GPU and no torch.
PIPELINE = os.environ.get("RT_PIPELINE") or "local"
if PIPELINE not in ("local", "modal"):
    raise SystemExit(f"rt-server: RT_PIPELINE must be 'local' or 'modal', not {PIPELINE!r}")
PIPELINE_BIN = REPO / ("pipeline" if PIPELINE == "local" else "remote") / ".venv" / "bin"  # created by `uv sync` there
TRANSCRIBE = "rt-transcribe" if PIPELINE == "local" else "rt-transcribe-modal"


def default_data_dir() -> Path:
    """Jobs database and job folders (RT_DATA_DIR overrides)."""
    return Path.home() / ".local" / "share" / "rt-transcriptor"


def _default_terms() -> str | None:
    """The server's terms for jobs that name none (RT_DEFAULT_TERMS text, or RT_DEFAULT_TERMS_FILE).
    Private: an error names the variable, never the text."""
    text, src = os.environ.get("RT_DEFAULT_TERMS") or None, "RT_DEFAULT_TERMS"
    if text is None and (f := os.environ.get("RT_DEFAULT_TERMS_FILE")):
        src = "RT_DEFAULT_TERMS_FILE"
        try:
            text = Path(f).expanduser().read_bytes()
        except OSError as e:
            raise SystemExit(f"rt-server: {src}: cannot read the file ({e.strerror})") from None
    if text is None:
        return None
    try:
        return clean_terms(text.replace("\\n", "\n") if isinstance(text, str) and "\n" not in text else text) or None
    except TermsError as e:
        raise SystemExit(f"rt-server: {src}: {e}") from None


def _paths(v: str | None, default: list[Path]) -> list[Path]:
    if not v:
        return default
    return [Path(p).expanduser().resolve() for p in v.split(os.pathsep) if p.strip()]


@dataclass
class Settings:
    host: str = os.environ.get("RT_HOST", "127.0.0.1")
    port: int = int(os.environ.get("RT_PORT", "8765"))
    data_dir: Path = Path(os.environ.get("RT_DATA_DIR", default_data_dir())).expanduser()
    pipeline: str = PIPELINE
    # pipeline CLIs (separate venv: the server never imports torch/mlx/modal)
    transcribe_cmd: str = os.environ.get("RT_TRANSCRIBE_CMD", str(PIPELINE_BIN / TRANSCRIBE))
    apply_cmd: str = os.environ.get("RT_APPLY_CMD", str(PIPELINE_BIN / "rt-apply-edits"))
    # optional shared secret: Authorization: Bearer <key>  (or X-API-Key)
    api_key: str | None = os.environ.get("RT_API_KEY") or None
    # jobs from a local path are allowed only inside these folders (default: home)
    allowed_dirs: list[Path] = field(default_factory=lambda: _paths(os.environ.get("RT_ALLOWED_DIRS"), [Path.home()]))
    # client path prefix -> server path prefix, for clients that do not share the server's
    # filesystem (server in a container): "host_prefix=server_prefix;..."
    path_map: PathMap = field(default_factory=lambda: PathMap.parse(os.environ.get("RT_PATH_MAP", "")))
    job_timeout_s: int = int(os.environ.get("RT_JOB_TIMEOUT", str(4 * 3600)))
    # recordings and jobs are deleted this many days after they finished (0 = keep forever)
    retention_days: float = float(os.environ.get("RT_RETENTION_DAYS", "14"))
    # extra Host names accepted besides the loopback ones (DNS-rebinding guard), comma-separated;
    # "*" accepts any Host (only sensible behind a reverse proxy that checks it)
    extra_hosts: list[str] = field(default_factory=lambda: [h.strip().lower() for h in
                                                            os.environ.get("RT_ALLOWED_HOSTS", "").split(",") if h.strip()])

    # set behind a hosted proxy that is not on this machine (Railway: x-real-ip): the header
    # with the client's address. Then every request not from loopback counts as public.
    client_ip_header: str = os.environ.get("RT_CLIENT_IP_HEADER", "").strip().lower()

    # Telegram bot: its key for /bot/* (unset = these routes do not exist) and the owner's Telegram ids
    bot_key: str | None = os.environ.get("RT_BOT_KEY") or None
    bot_admins: tuple[int, ...] = tuple(int(x) for x in os.environ.get("RT_BOT_ADMINS", "").replace(",", " ").split())
    quota_hours: float = float(os.environ.get("RT_QUOTA_HOURS", "0"))  # audio per user and month; 0 = no limit

    # transcript editor (docs/design/transcript-editor.md): models that edit the transcripts of
    # recordings before anybody gets them, the first one works, the others stand in. Empty = off.
    editors: tuple[str, ...] = tuple(x.strip().lower() for x in os.environ.get("RT_EDITORS", "").split(",") if x.strip())
    anthropic_key: str | None = field(default=os.environ.get("ANTHROPIC_API_KEY") or None, repr=False)
    # domain terms of every job and recording that names none ("terms": "" switches them off)
    default_terms: str | None = field(default_factory=_default_terms, repr=False)
    editor_monthly_usd: float = float(os.environ.get("RT_EDITOR_MONTHLY_USD", "0"))  # 0 = no limit

    # MCP login with the bot's accounts (OAuth 2.1, oauth.py; docs/design/mcp.md): the address
    # people and agents reach this server at, e.g. https://rt.example.com. Unset = no OAuth, and
    # /mcp/ stays the local admin's (RT_API_KEY).
    public_url: str = os.environ.get("RT_PUBLIC_URL", "").strip().rstrip("/")
    # redirect URIs an agent may register besides http://localhost / 127.0.0.1 (Claude Code):
    # claude.ai's connector callback (https://claude.com/docs/connectors/building/authentication)
    oauth_redirects: tuple[str, ...] = tuple(x.strip() for x in os.environ.get(
        "RT_OAUTH_REDIRECTS", "https://claude.ai/api/mcp/auth_callback,https://claude.com/api/mcp/auth_callback"
    ).split(",") if x.strip())

    @property
    def remote(self) -> bool:
        """The job runs elsewhere and goes on while this server restarts."""
        return self.pipeline == "modal"

    @property
    def jobs_dir(self) -> Path:
        return self.data_dir / "jobs"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobs.sqlite"

    @property
    def users_db_path(self) -> Path:
        return self.data_dir / "users.sqlite"

    @property
    def recordings_dir(self) -> Path:
        return self.data_dir / "recordings"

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


try:
    settings = Settings()
except PathMapError as e:  # a bad RT_PATH_MAP must stop the start with a readable message
    raise SystemExit(f"rt-server: {e}") from None
