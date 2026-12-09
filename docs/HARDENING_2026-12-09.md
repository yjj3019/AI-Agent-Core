# Hardening round – 2026-12-09

Follows `AUDIT_FABLE_2026-12-09.md` (first audit) and a second audit of the modules the first one did not read.
Most fixes have a test that fails without the fix (`tests/test_active_agent.py::HardeningTests`, `tests/test_audit2.py`, plus one each in `test_adaptive.py` and `test_webui.py`). Not covered by a failing-first test: the `.cmd` launcher lookup, the `save_state` fsync and the `probe.py` replace retry.

## Closed from the first audit's open items

| Item | Change |
|---|---|
| H1 server `readOnlyHint` trusted | `ServerConfig.trust_annotations` defaults to **False**; a server's own claim no longer makes a tool read-only. Opt in per server (web console: new checkbox). **Behaviour change.** |
| H2 resume after approval | `ResumeRefused` is raised only before anything ran; any other error spends the item. |
| Tool pinning lost on restart | Pins persist in an HMAC-signed file; a bad signature gives a report and a new baseline; a reconnect is not a re-approval. |
| Registry races | `ToolRegistry` has an RLock; MCP refresh holds it. |
| MCP timeout leaves a stuck server | stdio timeout kills the server; next call restarts it. |
| Tool that never returns | `ToolSpec.isolate=True` runs it in a killable spawned process. |
| Audit log silently lost | `PolicyGate(audit_required=True)` denies when the log cannot be written; logs rotate. |
| Inbox at rest | Optional `cipher=`, owner-only permissions, expired items purged. |
| Learner proposals lost on restart | Persisted queue, outbox notice. |
| Session approval too broad | Narrowed to "once" for inbox decisions. |
| Duplicate trigger events after restart | Persistent dedup (`seen.json`). |
| Webhook DNS rebinding | Resolve once, require all public, connect to the pinned IP. |
| DST | Cron uses `zoneinfo`. |
| Unknown side-effect state unnoticed | Ledger UNKNOWN entries are announced once on the outbox. |

## Second audit (modules not read before)

Reproduced before fixing:

| Sev | Finding | Fix |
|---|---|---|
| High | 5 KB .xlsx expands to 200 MB of text | Character budget (`MAX_TEXT_CHARS`) spent per cell/paragraph/shared string; nested docx tables no longer repeat |
| High | 408 KB .tar.gz makes `tarfile` allocate 839 MB (pax/GNU long header) | Headers pre-walked over a capped stream; special header >1 MB refused; the real read is also capped |
| High | 324-byte .pptx with nested `<p>` takes 13 s | `_paragraphs` is a single pass |
| High | `textsafe.strip` quadratic: 80 KB tool result froze the process 37 s | One linear scan (identical output to the old regex on 60,000 random inputs; 90 KB now 0.015 s) |
| Med | `add_tree` deleted documents it did not add | Prunes only paths an earlier `add_tree` of the same root recorded |
| Med | Deeply nested verdict raised `RecursionError` in GoalLoop/VerifiedAgent | `parse_json_object` catches it |
| Med | Difficulty routing scored attachment text | Attachment blocks are removed before scoring |
| Low | Non-ASCII token header: traceback, no 401 | Compare bytes inside `try` |
| Low | Secret-name check missed `pass`/`pwd`/`pw`/`key` | Pattern widened (still a heuristic) |
| Low | CRLF line continuation not joined in `_command_flags` | Pattern fixed |
| Low | Notes without id got a new id per read | Id derived from text |
| Low | Oversized image raised `ImageError` from `AttachmentSet.add` | Re-raised as `AttachmentError` |
| Low | `.cmd` launchers (npm, pytest) not found on Windows | `shutil.which` in `command_gate` and `Lexicon.add_help` |
| Low | `save_state` without fsync; `probe.py` without retry | fsync; shared `_replace` |

## Not done / limits

- Archive over the expansion limit: returns the members read so far plus a note (tested), instead of failing. A member cut off by the limit is dropped.
- A knowledge base indexed before this change has no `tree_roots` rows, so its stale documents are never pruned until the folder is indexed again (new rows then cover only files that still exist).
- `add_tree` still keys documents by relative path: `a/readme.md` and `b/readme.md` overwrite each other.
- `terminal_output` still mangles private-use characters (L3); `textsafe.strip` has no byte cap before sanitising; routing has no size-based term for attachments; files after the tenth are dropped without a note.
- `ATTACHMENT_BLOCK` was also quadratic on unterminated openers (found while checking the routing fix); it is now a linear scanner with the same results as the old regex (compared on 30,000 random inputs).
- The secret-name check is a heuristic; names such as `HOTKEY` and `BYPASS_CACHE` still pass (tested), `ACCESSKEY` is left to `redact`.
- Second-audit lows not changed (read only, not reproduced): streaming deltas held until final; `accept.py` checks without cancel/timeout; per-process note lock; unlocked `attached` read; direct test call skipping `PolicyGate`; "one-time" token wording; `citation_gate` vs attachment labels (unverified).
- Inbox encryption needs a host-supplied cipher; stdlib has none.
- Single-process design; abandoned non-isolated Python tool threads keep running.
- `restrict_to_owner` on Windows uses `icacls`; checked: after the call only the owning user has access (inherited SYSTEM/Administrators entries removed) and the file stays readable.
- Real-model / real-server behaviour is not measured here.
- Modules still unread by any audit: other test files, `examples/`, `evals/`, `calib/` data.
- The second audit's advisor review timed out; its findings were reproduced by running the experiments, not second-reviewed.
