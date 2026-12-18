# Changelog

## Unreleased

### Behaviour change (approved): `GoalLoop.continue_` with `plan=`
- Before: a goal continued after a wait or a finished round got only its stored next-step request. The plan board that
  the host passed as `GoalLoop(plan=...)` was not mentioned again.
- Now: when `plan` is set, the still-open plan steps of that session are appended to the continuation request
  (`plan.open_text(session)`; nothing is added when no step is open).
- Hosts that do not pass `plan=` are not affected. A host that does pass it sees one more block of text in each
  continuation request, and this can change what the model does next.

### Changed
- Web console and settings: the refusals and errors the page shows (settings validation, console requests, the
  KB Finder switch-off message a tool returns) are now in Korean. Names, values and library-level errors (model
  server, MCP, KB Finder service) are unchanged. The prompt-surface golden file did not change.

### Added (all opt-in, off by default)
- Web console: "저장한 설정으로 연결 시험" button on the KB Finder card. It sends one fixed read-only search
  (never the public web search) with the SAVED settings only, shows only the outcome class and the time taken (no
  answer text, no service error text), and writes the attempt and the outcome to the settings change log; if the attempt
  cannot be logged nothing is sent.
- `lacore.commands`: allow-listed argv-only commands (`run_command_read`, `run_command`).
- `lacore.jobs`: long-running background jobs with completion wake-up for waiting tasks.
- Task mode: skills, post-task review and plan board (`TaskAgent(reviewer=, skills=, plan=)`), checkpoints
  (`TaskAgent(checkpoint=)`), steering (`TaskAgent(steer=True)`, `Gateway(busy="steer")`).
- `lacore.toolguard`: cache, single flight and circuit breaker for read tools (`guard`, `ServerConfig.guard`).
- `Contract.requirements`: per-requirement judging; `GoalLoop(extract_requirements=True)` to split a goal.
- Web console: a "KB Finder" card on the settings tab (`settings.kbfinder`). Switch 1 (`enabled`) registers the three read
  tools; switch 2 (`web_search`) additionally registers the public web search pair, and a person approves each public query
  on the page before it is sent. Both are off by default; saving with switch 1 off also saves switch 2 as off, and the page
  greys switch 2 out while switch 1 is off. Every tool checks the current switches again when it runs, so a call that was
  waiting for an approval is not sent after a switch was turned off. The address is saved in the settings file; the token is
  only read from an environment variable named `LACORE_KBFINDER_...` (any other name is refused, so another service's token
  can never be sent to the typed address) and is never written. Each saved change is appended to
  `<settings>.changes.jsonl` (time, section, field names; booleans as old/new, text as "changed", never a key or address);
  if that line cannot be written the change is refused. This replaces `LACORE_KBFINDER_WEB` for the console; the Telegram
  example still uses the variable.

### Fixed
- A reply with no text that calls a tool that does not exist crashed the loop (`AttributeError` on `None`).
- `ENETDOWN`, `SSLZeroReturnError` and a bare `EOFError` from a host tool now count as "outcome unknown", like a
  lost connection. A plain `ssl.SSLError` still counts as a failure.
- A steer message read for a request that then failed is kept for the next request.
- The turn that runs an approved write is checkpointed, and a resumed task still reports that something was changed.
