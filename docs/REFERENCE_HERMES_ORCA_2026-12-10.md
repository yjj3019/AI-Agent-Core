# Reference study: Hermes Agent and Orca (2026-12-10)

Both repositories are MIT licensed (Nous Research 2025; Lovecast Inc. 2026). Read as shallow clones (Hermes at 2533372a, Orca at 38c88786, both 2026-12-09/10) kept outside this repository. Nothing was copied: the items below are ideas, to be written fresh. If code is ever copied, add the licence text to NOTICE.md.

Method: eight read-only inventories by a small model (about 160 mechanisms, each with file:line), then my own check of the claims that drive a recommendation, against the Hermes source (OBSERVED in source) and against lacore (OBSERVED by running it, or READ in lacore source). Whatever was not read is marked "not verified".

## Corrections to the reputation of the two projects
- Hermes "built-in learning loop": the code has turn-count and tool-iteration nudges, a background review fork, a skill write validator, and a recency-based curator (stale after 14 days, archived after 30, never deleted). It has **no outcome scoring of skills**. lacore's `SkillStore` scores skills by the runs that used them and retires poor ones, which Hermes does not do. `SOUL.md` is empty; session search makes no LLM call.
- Orca bots: Orca does not run tests itself. The path is trigger, bot, a worker told to own the pull request, then a wait on the PR capped at 2 fix attempts. The claim that its bots perform well could not be checked from source (no benchmark I could read): **not verified**.

## Recommended for lacore (ranked)
Evidence column: how the lacore gap was established.

| # | Idea | Source | lacore gap | Effort |
|---|---|---|---|---|
| 1 | **A model-server outage is not a job failure.** A run that failed with a transient provider error before any tool ran (Hermes: `session_api_calls == 0`, `cron/unreachable_retry.py:75-82`) is retried on a ladder (300/900/1800 s), does not raise a failure alert, and is never treated as the job's fault. Orca adds a usage-window hold (one recovery fire instead of many). | Hermes M9/M10, Orca O2 | OBSERVED: with the model server down, three slots disabled the job (`enabled: False`, `failures: 3`), sent "paused", and wrote `last_failure: "stopped with 'error'"` into the next prompt | small-medium |
| 2 | **Model cooldown in the role chain**: after a model fails with overload/rate-limit/network, skip it for `min(60*2^n, cap)` seconds (Hermes `agent/fallback_cooldown.py:101`: 60 s up to 4 h; a provider reset time wins). Reset on success. | Hermes #6, Orca account switching | READ: `Router` tries every model of the chain on every call with full retries, and keeps no state between calls (client.py chain loop) | small |
| 3 | **Runaway repetition guard** plus a **per-attempt stream lifetime cap**. Hermes judges a reply repetition-dominated when exact repeats cover half of it and at most half of the lines are distinct; the stop path acts only from 16,000 characters so asked-for repetition is delivered (`agent/repetition_guard.py:46,141-155`). The lifetime cap restarts per attempt (`stream_max_lifetime.py`). | Hermes #12, #13 | OBSERVED by grep: no repetition detection in lacore; READ: `_read_stream` has no total time limit (third-audit M7) | small |
| 4 | **Continuation of an answer cut by the output limit**, joined with overlap removal (KMP, minimum overlap 32 characters, at most 4 continuations; `turn_truncation.py:314-340`, `conversation_loop.py:280-321`). | Hermes #15 | READ: loop.py returns stop reason `truncated` for a cut plain answer; only `AdaptiveAgent` escalates, nothing continues | small-medium |
| 5 | **Idle-time watchdog for unattended runs**: interrupt a run only after N seconds without progress, not after N wall seconds (`cron/scheduler.py:1849-1918`). | Hermes M4 | READ: `RunBudget.max_seconds` is wall time, so a long run that makes progress and a stuck one are treated alike | medium |
| 6 | **Test hygiene**: a network fence at name lookup (`tests/conftest.py:1593-1602`), a golden snapshot of the model-facing prompt and tool schemas (`tests/ci/test_prompt_surface.py`), faults scripted in the fake server. | Hermes H5 #3, #7 | READ: no snapshot test of prompts or schemas exists in tests/ (grep); the stub servers are loopback only but nothing enforces it | small |
| 7 | **agentbench methodology**: errors stay in the denominator; infrastructure failures (server down) abort the run instead of counting as model failures (`evals/core_tool_deferral/README.md:59-75`, `orchestrator.py:88-99`). | Hermes H5 #11 | OBSERVED during this round: a skipped task and a failed task were easy to confuse; a server outage would be scored as failure | small |
| 8 | Time-based skill lifecycle (stale 14 d, archive 30 d, pinned exempt) next to outcome retirement. | Hermes H3 #10 | READ: lacore retires by outcome only; unused skills never age out | small |

## Already covered in lacore (checked, not proposed)
Argument coercion and validation (`tools.validate_args`), SSRF/private-address checks (notify, multimodal), invisible-character handling in memory, FTS in `knowledge.py`, cycle detection that nudges first and stops later (`loop.py` `max_cycles`), one retry on an empty answer, durable outbox plus a ledger for writes of unknown outcome (`Automation._housekeeping`), Retry-After parsing and jittered backoff.

## Not worth taking
Phase-function refactor of the loop, credential pools (one endpoint here), Electron/UI, systemd, plugin hosts, cloud/VM environment providers, 16-CLI adapter table, trajectory compression for training.

## Not verified
Hermes `route_classified_error` body, `approval/detection/*`, `agent/file_safety.py`; Orca's orchestrator implementation (only its guides were read), bot skill bodies, `watch-pr`. The inventories list their own unread files at the end of each note.
