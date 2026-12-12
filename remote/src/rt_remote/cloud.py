"""The few Modal operations the command needs (tests replace this class)."""

from __future__ import annotations

import os
from pathlib import Path

APP = os.environ.get("RT_MODAL_APP", "rt-transcriptor")
JOBS_VOLUME = os.environ.get("RT_MODAL_VOLUME", "rt-jobs")


class Gone(Exception):
    """The call cannot give a result any more; the message is for the user."""


class Temporary(Exception):
    """Network or Modal trouble that may pass."""


def explain(e: BaseException) -> Exception:
    """A Modal (or network) error as Gone or Temporary."""
    from modal import exception as me
    if isinstance(e, (Gone, Temporary)):
        return e
    if isinstance(e, me.AuthError):
        return Gone("Modal refused the credentials: check MODAL_TOKEN_ID / MODAL_TOKEN_SECRET")
    if isinstance(e, me.PermissionDeniedError):
        return Gone("this Modal token may not use the environment (role 'contributor' is needed)")
    if isinstance(e, me.NotFoundError):
        return Gone(f"not found on Modal: is the app deployed (deploy/modal/app.py)? {e}")
    if isinstance(e, me.OutputExpiredError):
        return Gone("the result on Modal has expired")
    if isinstance(e, me.FunctionTimeoutError):
        return Gone("the function on Modal ran into its time limit")
    if isinstance(e, me.ResourceExhaustedError):
        return Gone(f"Modal refused the work (spend or usage limit?): {e}")
    if isinstance(e, (me.ConnectionError, me.ServiceError, me.InternalError, OSError)):
        return Temporary(f"Modal is not reachable: {type(e).__name__}: {e}")
    return Gone(f"Modal: {type(e).__name__}: {e}")


class Cloud:
    def __init__(self):
        import modal
        self.modal = modal
        self.volume = modal.Volume.from_name(JOBS_VOLUME)

    def upload(self, key: str, files: dict[str, Path | bytes]) -> None:
        """All files appear together when the batch is closed; an interrupted upload leaves nothing."""
        import io
        with self.volume.batch_upload(force=True) as batch:
            for name, src in files.items():
                batch.put_file(io.BytesIO(src) if isinstance(src, bytes) else src, f"/{key}/in/{name}")

    def start(self, key: str) -> str:
        return self.modal.Function.from_name(APP, "transcribe").spawn(key).object_id

    def poll(self, call_id: str) -> dict | None:
        """The function's result, or None while it is waiting or running."""
        try:
            return self.modal.FunctionCall.from_id(call_id).get(timeout=0)
        except self.modal.exception.OutputExpiredError:
            raise
        except TimeoutError:  # the builtin one: "no output yet"
            return None

    def read(self, key: str, path: str) -> bytes | None:
        try:
            return b"".join(self.volume.read_file(f"{key}/{path}"))
        except (FileNotFoundError, self.modal.exception.NotFoundError):
            return None

    def cancel(self, call_id: str) -> None:
        self.modal.FunctionCall.from_id(call_id).cancel(terminate_containers=True)

    def remove(self, key: str) -> None:
        try:
            self.volume.remove_file(f"/{key}", recursive=True)
        except (FileNotFoundError, self.modal.exception.NotFoundError):
            pass
        except self.modal.exception.InvalidError as e:  # modal 1.7.0 says it this way
            if "No such file" not in str(e):
                raise
