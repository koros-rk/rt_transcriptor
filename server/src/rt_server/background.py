"""Run rt-server in the background without a console (Windows: the scheduled task starts
`pythonw.exe -m rt_server.background` at logon; works on any OS).

* settings: <config_dir>/env (KEY=VALUE, e.g. RT_API_KEY, HF_TRANSCRIPTION_TOKEN, RT_ALLOWED_DIRS);
  a variable already set in the environment wins
* output: <data_dir>/server.log (pythonw has no stdout/stderr), rotated to server.log.1 at 10 MB
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .paths import config_dir, default_data_dir, read_env_file

LOG_MAX = 10 * 2**20


def open_log(data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    log = data_dir / "server.log"
    try:
        if log.stat().st_size > LOG_MAX:
            os.replace(log, log.with_name("server.log.1"))
    except OSError:
        pass
    return open(log, "a", encoding="utf-8", errors="replace", buffering=1)


def main() -> None:
    for k, v in read_env_file(config_dir() / "env").items():
        os.environ.setdefault(k, v)
    f = open_log(Path(os.environ.get("RT_DATA_DIR", default_data_dir())).expanduser())
    sys.stdout = sys.stderr = f
    import time
    print(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} rt-server (background) starting", flush=True)
    from .main import main as server_main  # settings are read at this import: after the env file
    sys.argv = [sys.argv[0]]
    server_main()


if __name__ == "__main__":
    main()
