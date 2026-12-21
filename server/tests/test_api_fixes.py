import pydantic
import pytest

from rt_server import api, service


def test_edit_without_text_only_relabels():
    e = api.Edit(i=3, lang="uk")
    assert e.model_dump(exclude_none=True) == {"i": 3, "lang": "uk"}      # no "text": the line is kept
    assert api.Edit(i=3, text="").model_dump(exclude_none=True) == {"i": 3, "text": ""}  # explicit delete
    with pytest.raises(pydantic.ValidationError, match="needs 'text'"):
        api.Edit(i=3)


def test_health_retries_a_pipeline_error_but_keeps_success(monkeypatch):
    calls = []

    class R:
        def __init__(self, ok):
            self.returncode, self.stdout, self.stderr = (0, '{"platform": "mac"}', "") if ok else (1, "", "boom")

    outcome = {"ok": False}
    monkeypatch.setattr(service.subprocess, "run", lambda *a, **k: calls.append(1) or R(outcome["ok"]))
    monkeypatch.setattr(service, "_platform_info", None)
    clock = {"t": 1000.0}
    monkeypatch.setattr(service.time, "time", lambda: clock["t"])
    assert "error" in api.platform_info() and len(calls) == 1
    clock["t"] += 5
    assert "error" in api.platform_info() and len(calls) == 1          # within the TTL: cached
    outcome["ok"] = True
    clock["t"] += service.PLATFORM_ERROR_TTL + 1
    assert api.platform_info() == {"platform": "mac"} and len(calls) == 2  # repaired pipeline seen
    clock["t"] += 10_000
    assert api.platform_info() == {"platform": "mac"} and len(calls) == 2  # success stays cached
