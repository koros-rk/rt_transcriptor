import json
import os
import stat
import sys
from pathlib import Path

import pytest

from rt_pipeline.gpu_mem import PeakSampler
from rt_pipeline.llm.llamacpp import LlamaCppLLM

HERE = Path(__file__).parent


@pytest.fixture
def server(tmp_path, monkeypatch):
    exe = tmp_path / "llama-server"
    exe.write_text(f"#!{sys.executable}\nimport runpy, sys\nrunpy.run_path({str(HERE / 'fake_llama_server.py')!r}, run_name='__main__')\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "req.jsonl"
    monkeypatch.setenv("FAKE_LLAMA_LOG", str(log))
    vals = iter([3 * 2**30, 5 * 2**30] + [4 * 2**30] * 10_000)

    def make(reply):
        monkeypatch.setenv("FAKE_LLAMA_REPLY", json.dumps(reply))
        llm = LlamaCppLLM("unsloth/Qwen3.5-9B-GGUF", model_path=str(tmp_path / "m.gguf"), exe=str(exe),
                          sampler=PeakSampler(every=0.01, read=lambda: next(vals)))
        return llm, lambda: [json.loads(x) for x in log.read_text().splitlines()]

    made = []
    yield lambda reply: made.append(make(reply)) or made[-1]
    for llm, _ in made:
        llm.close()


def test_template_and_greedy_stream(server):
    llm, reqs = server(["[{\"i\": 1,", " \"fix\": []}]\n[{\"i\"", ": 2}]\n"])
    prompt = llm.chat_prompt("rules")
    assert prompt == "<|user|>rules<|assistant|>"
    pieces = list(llm.stream(prompt, 50))
    # every newline ends a piece (local_edit's repeated-line stop relies on it)
    assert pieces == ["[{\"i\": 1,", " \"fix\": []}]\n", "[{\"i\"", ": 2}]\n"]
    assert llm.last_tokens == 3
    assert not Path(llm.server.key_file).exists()  # key file removed once the server is up
    assert llm.server.key not in " ".join(llm.server.proc.args)
    r = reqs()
    assert r[0]["body"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert {k: r[1]["body"][k] for k in ("temperature", "top_k", "seed", "n_predict", "cache_prompt", "stream")} == \
        {"temperature": 0, "top_k": 1, "seed": 0, "n_predict": 50, "cache_prompt": True, "stream": True}
    assert llm.peak_memory_gb() == 2.0  # 5 GiB peak - 3 GiB at start


def test_early_stop_closes_stream(server):
    llm, reqs = server(["same line\n"] * 2000)
    out, n = "", 0
    for piece in llm.stream("p", 5000):  # the loop of local_edit.edit_transcript.ask
        out += piece
        n += 1
        ls = [x for x in out.splitlines() if x.strip()]
        if piece.endswith("\n") and len(ls) >= 3 and ls[-1] == ls[-2] == ls[-3]:
            break
    assert n == 3


def test_server_stopped_on_close(server):
    llm, _ = server(["x"])
    proc = llm.server.proc
    llm.close()
    assert proc.poll() is not None


def test_server_crash_reported(tmp_path):
    exe = tmp_path / "llama-server"
    exe.write_text(f"#!{sys.executable}\nimport sys; sys.exit(3)\n")
    exe.chmod(0o700)
    with pytest.raises(RuntimeError, match="exited with code 3"):
        LlamaCppLLM("x", model_path="m.gguf", exe=str(exe), sampler=PeakSampler(read=lambda: None))
