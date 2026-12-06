# Workflows

Sequence diagrams for the main flows. Names: **Agent** = a coding agent following the skill,
**MCP** = the MCP tools (`rt-mcp` over stdio or `/mcp/` in the server; both make the HTTP calls
shown), **API** = the FastAPI app behind the Guard, **DB** = `jobs.sqlite`, **Worker** = the
server's worker thread, **Pipe** = the `rt-transcribe` process tree, **Out** = the job's `out/`
folder.

## 1. Headless job, end to end (with hint rerun and agent edits)

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant Agent
    participant MCP
    participant API
    participant DB
    participant Worker
    participant Pipe as Pipe (rt-transcribe)
    participant Out as Out (job folder)

    User->>Agent: transcribe ~/call.mov, 2 speakers
    Agent->>MCP: platform_info()
    MCP->>API: GET /health
    API-->>MCP: status ok, pipeline {platform, implemented, ...}
    Agent->>MCP: transcribe_file(path, mode=headless, speakers=2)
    MCP->>API: POST /jobs/from-path {path, options}
    API->>API: absolute? inside RT_ALLOWED_DIRS? exists?
    API->>DB: insert job (queued)
    API->>Worker: wake
    API-->>MCP: 201 job {id, status: queued, queue_position}
    Agent->>MCP: wait_for_job(id)
    loop every 3 s until done/failed/cancelled or timeout
        MCP->>API: GET /jobs/{id}
        API->>Out: read pipeline_status.json (stage)
        API-->>MCP: job {status, stage}
    end
    Worker->>DB: claim oldest queued → running
    Worker->>Pipe: rt-transcribe input -o out --mode=headless --speakers=2 (own process group)
    Worker->>DB: store pid
    Pipe->>Out: extract → preprocess → diarize (child worker, cache) → asr → outputs
    Pipe->>Out: transcript.*, word_confidence.json, edit_request.json, edit_input.tsv, edit_rules.md, edit_confidence.tsv
    Pipe->>Out: result.json, pipeline_status.json = done
    Pipe-->>Worker: exit 0
    Worker->>DB: status done
    MCP-->>Agent: job {status: done, result}

    Note over Agent: Hint pass only if some input_tsv line has lang containing ru
    Agent->>MCP: get_edit_request(id)
    MCP->>API: GET /jobs/{id}/edit-request
    API-->>Agent: {request, rules, input_tsv, low_confidence}
    Agent->>Agent: write one ≤60-word Russian hint (references/hint.md)
    Agent->>MCP: rerun_with_hint(id, hint)
    MCP->>API: POST /jobs/{id}/rerun {prompt}
    API->>Out: agent_edits* → prevG_agent_edits*, transcript_raw.json → .prev, delete pipeline_status.json
    API->>DB: queued (options.prompt = hint, no_mp3 = true)
    Agent->>MCP: wait_for_job(id)
    Worker->>Pipe: rt-transcribe input -o out --prompt=... --no-mp3 ...
    Pipe->>Out: delete result.json, word_confidence.json, edits_local*.json, local_edit_log.json
    Pipe->>Out: diarization from cache, ASR again (hint used by Whisper turns), new outputs
    Pipe-->>Worker: exit 0
    Worker->>DB: done

    Agent->>MCP: get_edit_request(id)
    MCP->>API: GET /jobs/{id}/edit-request
    API-->>Agent: rules + input_tsv + low_confidence (new run)
    loop one call per ~60 lines
        Agent->>MCP: apply_edits(id, [{i, text, lang?}, ...])
        MCP->>API: POST /jobs/{id}/edits
        API->>Out: write agent_edits_NNN.json (per-job lock)
        API->>Pipe: rt-apply-edits out agent_edits_NNN.json
        Note right of Pipe: first edit: transcript.json → transcript_raw.json, re-render transcript.* with orig_i, edited=true
        Pipe-->>API: exit 0, summary
        API->>Out: append to agent_edits.json
        API-->>Agent: {applied, batch, utterances, message}
    end
    Agent->>MCP: get_transcript(id, md)
    MCP->>API: GET /jobs/{id}/transcript?format=md
    API-->>Agent: transcript.md
    Agent->>User: deliver a copy (speakers renamed in the copy only), offer purge
```

Inside the pipeline (the `Worker->>Pipe` run above) the order is:

1. Validate options, pinned models and platform; create `out/`; remove old `result.json`,
   `word_confidence.json` and local-edit files (`edits_local*.json`, `local_edit_log.json`).
2. `extract`: ffmpeg → `audio.wav` + `<stem>.mp3`.
3. `preprocess`: ffmpeg filter → `audio_norm.wav` (ASR input only).
4. `diarize`: cache hit, or `workers diarize` in a child (token in its env), retry on CPU on
   failure; merge turns (drop < 0.5 s; join same speaker, gap ≤ 1 s, ≤ 30 s).
5. `asr`: language-ID per turn, speaker priors, `pick_lang`; Parakeet UK for uk/en turns
   (mac: child `workers asr`), Whisper for the rest with the prompt and same-speaker context;
   hallucination filter; utterances (gap ≤ 1.5 s); `Спікер N` names; `word_confidence.json`.
6. `outputs`: `transcript.md/.txt/.srt/.json`.
7. Edit request files; `result.json`; `done`.

Details and thresholds: [pipeline.md](pipeline.md).

## 2. Model-mode job

```mermaid
sequenceDiagram
    autonumber
    participant Agent
    participant API
    participant Worker
    participant Pipe as Pipe (rt-transcribe)
    participant LE as local_edit (child)
    participant LLM as LLM runtime
    participant Out

    Agent->>API: POST /jobs/from-path {path, options: {mode: model}}  (MCP transcribe_file mode=model)
    API-->>Agent: 201 job
    Worker->>Pipe: rt-transcribe input -o out --mode=model
    Pipe->>Out: stages extract … outputs (as in headless)
    Pipe->>Out: pipeline_status.json = local_edit {llm}
    Pipe->>Pipe: drop audio, platform.free_asr_memory()
    Pipe->>LE: python -m rt_pipeline.local_edit out --model qwen3.5-9b
    alt macOS
        LE->>LLM: mlx_lm.load(pinned repo) in the same child
    else Linux / Windows
        LE->>LLM: start llama-server 127.0.0.1:random, key file, -c 8192 -ngl 999 --jinja --reasoning-budget 0
        LLM-->>LE: GET /health → 200
    end
    loop per chunk of ≤ 600 words
        LE->>LLM: chat_prompt(rules + rows + reminder)  (POST /apply-template)
        LE->>LLM: stream greedy, ≤ 1200 tokens  (POST /completion, SSE)
        LLM-->>LE: JSONL {i: N, fix: [[old, new]]} / {i: N, drop: true}
        LE->>LE: parse, de-duplicate, re-target, guard_pair() each pair
    end
    LE->>Out: edits_local.json, edits_local_pairs.json
    LE->>Out: apply_edits → transcript_raw.json + edited transcript.*
    LE->>Out: local_edit_log.json
    LE->>LLM: stop (llama-server terminated)
    LE-->>Pipe: exit 0
    alt local edit failed (non-zero exit)
        Pipe->>Pipe: log local post-edit FAILED, keep raw transcript
    end
    Pipe->>Out: edit_request.json (state: already post-edited by local model … | raw ASR), edit_input.tsv from current transcript
    Pipe->>Out: result.json {edited_by, local_edit_failed}, status done
    Pipe-->>Worker: exit 0
    Agent->>API: GET /jobs/{id}/transcript?format=md
```

A failing local edit never fails the job: `result.local_edit_failed` is `true`, the edit request
says `raw ASR`, and the reason is in `GET /jobs/{id}/log`. On Linux/Windows the usual cause is a
missing llama.cpp build (`--llm` / `-Llm` not run) or GPU driver problem.

## 3. Cancel

```mermaid
sequenceDiagram
    autonumber
    participant Client
    participant API
    participant DB
    participant Worker
    participant Tree as Pipeline process tree

    Client->>API: DELETE /jobs/{id}  (MCP cancel_job)
    API->>Worker: cancel(id)
    Worker->>DB: UPDATE status=cancelled WHERE status IN (queued, running)
    alt job was queued
        Note over Worker: never claimed, nothing to stop
    else job is running
        Worker->>Tree: terminate (POSIX: SIGTERM to the process group, Windows: TerminateJobObject)
        Tree->>Tree: POSIX: SystemExit(143) → cleanup temp wavs, pipeline_status.json = failed
        opt still running after 15 s
            Worker->>Tree: kill (SIGKILL to the group / Job Object)
        end
        Tree-->>Worker: exit
        Worker->>Tree: close(): kill leftovers (ffmpeg, workers, llama-server), close job handle
        Worker->>DB: finished, returncode (status stays cancelled)
    end
    API-->>Client: job {status: cancelled}

    opt DELETE /jobs/{id}?purge=true
        API->>Worker: wait_released(id) (≤ 20 s)
        alt released
            API->>API: rmtree DATA/jobs/{id}, delete record
            API-->>Client: {id, purged: true}
        else still stopping
            API-->>Client: 409 job is still stopping, retry
        end
    end
```

A finished job is returned unchanged by `DELETE` without `purge`. A cancelled (or failed) job can
be re-queued with `POST /jobs/{id}/rerun`.

## 4. Server restart

```mermaid
sequenceDiagram
    autonumber
    participant SM as Service manager (launchd / systemd / Task Scheduler)
    participant Old as rt-server (old)
    participant Tree as Running pipeline tree
    participant DB
    participant New as rt-server (new)

    SM->>Old: stop (SIGTERM, Windows: task stop ends the process)
    alt graceful (POSIX)
        Old->>Old: lifespan exit → Worker.shutdown(): stop taking jobs
        Old->>Tree: terminate, kill after 15 s
        Tree-->>Old: exit
        Old->>DB: job → failed interrupted by server shutdown
        Old-->>SM: exit (manager waits up to 40 s, then kills)
    else server killed (crash, SIGKILL, Windows task stop)
        Note over Tree: POSIX: the pipeline's own session survives the server<br/>Windows: the Job Object handle closes → whole tree killed
    end
    SM->>New: start
    New->>DB: open JobStore
    loop each job still marked running with a pid
        New->>New: command line of pid contains the pipeline command?
        opt yes (not a reused pid)
            New->>Tree: kill_stale (SIGKILL to the process group / taskkill /T /F)
        end
    end
    New->>DB: running → failed interrupted by server restart
    New->>New: start worker thread, queued jobs run in FIFO order
```

Both installers' "update" paths restart the service, so a job running during an update ends as
`failed`; check `GET /health` (`running`, `queued`) before updating, and re-queue with
`POST /jobs/{id}/rerun` afterwards.
