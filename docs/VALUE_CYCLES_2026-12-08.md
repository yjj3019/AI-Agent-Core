# Value cycles 2026-12-08 (Fable analysis -> fix, 3 rounds)

Method: Fable (read-only) analysis, failing test first, full suite after each round (475 -> 485 -> 494 -> 497 passing).
Nothing here was measured against a real model server ("implemented, unmeasured").

## Round 1 (8 items)
1. `run()` folds a trailing user turn left by a failed turn (no user,user). Content parts stay parts.
2. `Catalog.learn_windows` registers the context length the server reports for ids the catalog does not know (web UI connect).
3. Memory search: Hangul stem + particle ("백업은" found by "백업").
4. `truncate_to_tokens` / `chunk_text` stay within the cap on mixed CJK/ASCII text.
5. Text-protocol invalid call gets a "resend only the block" reply instead of "Unknown tool".
6. Scheduler: a failed save no longer wedges jobs; `run_forever` survives errors (backoff, `on_error`, one stderr line per streak).
7. Delegation: truncated tasks and tasks beyond `max_subtasks` are reported (`not_run`).
8. `learn.grounded` ignores folded model summaries and loop-made turns.

## Rounds 2-3 (Fable found regressions in my own fixes)
- Fold stringified image parts -> `_fold_content`. Fold separator U+2063 lets `learn._typed_part` split real vs loop text.
- Attachment text could forge the separator and become "typed" -> attachments are stripped first.
- `learn_windows` no longer overrides an explicit settings window or a probed model's capabilities; embedding/rerank ids are skipped; bounded to 4M.
- Particle bigrams no longer link "작업은" to "백업은".
- `_run_due` isolates per-job errors. `Scheduler.held()` added.
- Truncated tool call 3x in a row stops with `truncated`. Tool schema tokens count against the compress trigger (floor: half).
- `GoalLoop.approve` no longer double-counts the pending run's usage (behavioural test added).
- `add_checked`: same text + new tags -> `updated` (new outcome value).
- Web UI `convs` bounded to 50 (LRU).

## Caller-visible changes (defaults)
- A user message after a failed turn is merged into that turn (was: two user turns in a row).
- Memory search can match more Korean notes.
- Compression can start earlier when many tools are registered.
- `add_checked` may return `updated`. `Scheduler.tick(release=False)` / `held()` are new.

## Known, not fixed
- Text-mode unclosed `<tool_call>` with finish_reason=length returns the half call as the answer (default change; GoalLoop treats `truncated` as an answer).
- Fold is refused into a text-mode `<tool_result ` turn, so that history can still end user,user.
- `Catalog` rebuild on a models-settings save drops learned windows until reconnect; `unknown`/`missing` UI cues after a server switch.
- Tools-eat-window diagnosis; `Scheduler.recover()` for a corrupt state file; `take_held()` drain.
- `Job.events` unbounded; MCP 404 re-send (judged safe); registry lock (no unregister exists).
- Summary-without-pin containing the literal pin text passes `user_only`.
