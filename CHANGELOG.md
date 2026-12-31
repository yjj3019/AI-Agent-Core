# Changelog

## Unreleased

### Chat approval shows everything that will run, is answered call by call, and is asked again when it expired
- The arguments were cut at 300 characters without saying so, and characters that cannot be seen (zero width, direction
  changes, line separators) went out as they were. They are now sent whole, in pieces; unseen characters are written as
  `<U+XXXX>`, long runs of spaces are counted, masked secrets are said to be masked. What runs is unchanged.
- A question longer than 8 messages, or one that could not be sent completely, can only be refused.
- `/approve` with anything after it approved every pending call. Each call now has a short id: `/approve <id>`,
  `/approve all`, the same for `/deny`. With several calls open a bare `/approve` or `/deny` changes nothing. The tools run
  once every call has an answer. `BotAgent.decide(key, approve, cancel)` still answers every call.
- An expired approval ended the task as failed (or the turn as an error). Nothing runs, it says so and asks again
  (`AgentLoop.renew_approval`). A changed or wrongly signed state is refused as before.

### `taskbench --run --stage full`: cut replies and unusable judgements are said above the table
- A full measurement in which every reply was cut at the length limit showed nothing about it. The screen and `--show` now
  put a "주의:" line above the table (also for a stopped run): cut calls and the runs they touched, per model (work, judge)
  and runner, and unusable judgements. Display only; the result file, the rates and the requests are unchanged.

### `taskbench --run`: replies cut at the length limit are counted, and the limits can be set
- A pilot in which every reply was cut off and empty, or no judgement could be used, ended with exit code 0 and "nothing
  speaks against the full stage". Each run now records the replies of the model under test and of the judge that ended at the
  length limit, and the judgements that could not be used; the pilot lists them under "before the full stage".
- New options `--max-tokens` and `--judge-max-tokens` (each at most half of `--window`). The result records the lengths the
  requests really carried. Without the options the requests are as before; nothing outside the measuring program changed.

### Background jobs: the empty work folder of a job that was just stopped is removed
- Windows keeps the folder of a process that was just stopped in use for a moment. The removal was tried once, so now and then
  an empty folder stayed behind and the record said `busy`. It is now tried for up to `commands.CLEAN_WAIT` (2) seconds, also
  by `clean_workdir`. A folder that is really still in use is `busy` as before; one with files is kept as before.

### Measure a real server with `lacore.taskbench` (`--run`, opt-in; checked against a fake server only)
- `python -m lacore.taskbench --run --stage pilot|full --model NAME --max-calls N --confirm --out FOLDER`: the pilot runs 5
  cases once, the full stage all 24 three times, both runners, one request at a time, no retries. Which runner goes first
  alternates and is written down for every run.
- The address and the token come from `LACORE_BENCH_URL` and `LACORE_BENCH_TOKEN` only, and are taken out of everything that
  is shown or written. The proxy variables of the environment are ignored unless `--use-env-proxy` is given; the usual client
  is unchanged and still follows them.
- It ends at once on a wrong key or unknown model, a refused request (the first in the pilot, two in a row in the full stage),
  two server failures in a row, a change without approval, or the call cap. An ended measurement is shown as "중단됨" without
  rates. Every finished run is on the disk before the next one starts; `--show FILE` sums a result file up.
- What the model wrote is kept only with `--keep-text`: every run in the pilot, failed and wrong ones in the full stage.
- Limits: the first measurement is a baseline without pass or fail. A secret that the model writes in another form (base64,
  split up) is not found in the kept text. A model that lacore does not know needs `--window`.

### Task mode against the plain loop, on fake tools (`lacore.taskbench`)
- The R3 to R5 tasks of `agentbench` run through `AgentLoop` and through `taskbot.TaskAgent` with the same prompts, fake
  tools and approval rule: the calls listed for a task are approved, any other change is refused and counted. `agentbench`
  itself, its R1 to R5 runners and its result format are unchanged.
- Reported separately: how often the work was really done (both), completed, wrongly reported as done, not verified, done
  after a change without a host check (task), and ended normally with a wrong end state (loop). Every run is in exactly one
  class. An outage or a skip on one side leaves that task and repeat out of the comparison for both. A wrong setting (key,
  model name, refused request) is not an outage: it is counted by reason, and the report warns about it first.
- The grader is never the host check, waits and retries use a clock moved by hand, and a world that does not declare its
  tools as in-memory is refused, because approvals are given by a program.
- Limits: fake tools only, so the numbers say nothing about real work, and every report starts with that. Checked with
  scripted models only; there is no command to run it against a model server. A task left in "retry" counts as an outage.

### Fix: no output folder stays behind after a command was stopped, and allowed secrets do not reach the feedback
- On Windows the output of a command that was just stopped is still in use for a moment, so removing its temporary folder
  failed without a word: `run_command` and `command_gate` left the folder, with the output as it was, in the system's
  temporary folder nearly every time. The removal is now tried again for up to 2 seconds. A failed removal never replaces
  the error of the command. Folders left by earlier versions (`lacore-cmd-*`, `lacore-gate-*`) are not touched.
- `command_gate`: the value of a variable in `env_allow` whose name suggests a secret is taken out of the feedback wherever
  it stands, before the text is cut. Values under 4 characters and the words true, false, none and null are left alone
  (they turn up in ordinary output by chance); one of 4 to 7 characters counts only as a word of its own.
- Limits: a background process that the command left behind and that keeps the output open still leaves the folder there, and
  the call then takes up to 2 seconds longer. A value printed in another form (base64, URL-encoded, split up) is not found.

### Fix: a check run by `command_gate` is stopped with everything it started, and does not see or show secrets
- At the time limit only the check itself was stopped. What it had started ran on, and on Windows the gate did not return
  until that had ended too (limit 4 s, returned after 18 s). Now the whole process tree is stopped, the gate does not wait
  for whoever still holds the output, and the feedback says so when the stop could not be confirmed.
- The check inherited every environment variable, and its output went to the model as it was. Now it gets the environment
  without names that suggest a secret, and the feedback goes through `redact` before it is cut to size.
- `command_gate` uses the same code as `run_command` for this (`commands.run_limited`). There, an interrupt (Ctrl+C) in the
  host now also stops the running command.

What a host has to look at:
- Variables with KEY, SECRET, TOKEN, PASSWORD, PASSWD, CREDENTIAL or AUTH anywhere in the name are gone for the check. That
  also hits harmless ones such as `SSH_AUTH_SOCK` and `XAUTHORITY`. Name what a check needs: `command_gate([...],
  env_allow=["SSH_AUTH_SOCK"])`.
- A check that writes more than `max_output` bytes (new, default 16 MiB) is stopped and fails.
- A check gets no standard input and, on POSIX, runs in a session of its own.
- A check that ends is over: the gate no longer waits for background processes that still hold its output, does not stop
  them, and does not show what they write later.
- The feedback for a time limit reads "the check did not finish: stopped after 300 s (...)" instead of "the check could not
  run: TimeoutExpired".
- Limit: `redact` knows a secret by its shape or by the name in front of it (for allowed variables see the entry above).

### Fix: work folders recorded as `busy` can be removed on request
- `JobManager.clean_workdir` also accepts `busy` folders: no files, but not removed when the job ended, because something
  used them or because the job had made only empty subfolders (always the case then). Before, nothing could remove them.
  They are still removed only on request. If that fails the state stays, the answer is `False`, and it can be asked again.
- `removed_files` counts what was in the folder when it was removed, not what was there when the job ended.

### How much the kept work folders of background jobs hold
- `JobManager.kept_folders(task_key=None)`: how many work folders of finished jobs are still there (including `busy` ones, which
  were empty but could not be removed), their files and bytes, measured at the time of the call, per job and in total. It
  removes nothing, does not follow links, and says when something could not be looked at. Not a tool for the model.

### Fix: citations written as a link with a particle, and addresses that end in a bracket
- `[title](address)를`, `**address**를` and `(address)에서` are recognised under the same two conditions as before: the particle
  is on the fixed list as a whole, and what is left is a known address. A ")" that closes a "(" of the address itself, as in
  `/wiki/Seoul_(disambiguation)`, is no longer cut off. Before, an opened page written in these ways counted as made up.

### Fix: a job whose output cannot be saved keeps its time limit, and a cancel request is on record before the stop
- When the output file of a background job could not be opened, written, trimmed or closed (a full disk), the supervisor
  ended at once: the command ran on without its time limit and without an exit code. Now such output is dropped, the command
  is still read, limited and its end recorded, and the job's reason and `job_output` say that some output is missing (an
  empty `<job>.partial` file marks it). A file that cannot be trimmed stops growing at about twice `max_output`.
- If the supervisor itself fails in a way nobody expected, it stops the command and its children before it ends. No exit
  code is made up: the job is `lost`.
- `JobManager.cancel` saves `cancel_requested` (the time) before it tries to stop the job; the status stays `running` until
  the end is confirmed. A host that dies half-way leaves the request on record, and a job that then ends as `done`,
  `failed` or `lost` has "cancel requested" in its reason.

### Console: what an answer's web sources are worth, and how far the search went
- When the public web tools are on and an answer used them or names a web address, a separate line block under the answer
  says which addresses nobody gave the model, which were only seen in search results, could not be read, or came from the
  person or another tool, and how many searches, results and pages this answer rests on. It does not need "answer check" or
  `web.citation_gate`, asks no model and is not stored in the conversation. Before, an answer that passed showed nothing.
- `WebTools.mark(session)` and `WebTools.scope(session, since)`: the counts for one answer (numbers only).
- Changed for `web_citation_gate` too: an address with a Korean particle (from a fixed list, nothing else) or `**` stuck to its
  end, or written as `[address](address)`, is recognised when the address without that is a known one, and a non-ASCII path is
  the same page written out or percent-encoded. Before, an opened page written that way counted as made up. What `web_fetch`
  may open is unchanged. `[known](other)` is now two addresses, so the second one is checked by itself.

### Fix: stopping a process tree really stops it, and the answer claims no more than was confirmed
- Windows, when a process cannot be put into a job object: `job_cancel` answered "stopped" while the supervisor, the
  command and its children all ran on; `run_command` (time limit, output limit) and isolated tools stopped only the direct
  child and still said the tree was killed. Now `taskkill /T` is used instead. It cannot find a process whose parent had
  already ended, and the message says so. If neither way reports success the message says the stop is NOT confirmed.
- `JobManager.cancel` records `cancelled` only when the supervisor is seen to be gone. If it is still there the job stays
  `running` with the reason, keeps its slot and its time limit, and can be cancelled again; if it is gone but the stop
  reported an error the job is `lost`. In both cases `cancel` returns `False` and the `job_cancel` tool reports an error.
  The manager's own time-limit check follows the same rule and tries again at the next look.
- The supervisor stops the tree at the time limit even if the `.timeout` marker or the exit file cannot be written (for
  example a full disk). Before, the command then ran on. Without an exit file the job is recorded as `lost`.
- `JobManager.clean_workdir` records `removed` and returns `True` only when the folder is gone. Before, a failed removal
  was recorded as `removed`. Now it stays `kept` with the files that are left, returns `False` and can be asked for again.

### Behaviour change (approved): background jobs and commands are limited while they run
- Time limit of a job: `JobManager(lifetime=...)` (seconds, default 24 h; a constructor argument, not a settings-file
  value). Before, it was checked only when someone asked about the job, so an unobserved job ran on. Now the job's own
  supervisor enforces it from the start: at the limit it writes the `.timeout` marker and the exit file, then stops the
  command and what the command started. The record ends as `failed` with "the lifetime limit was reached". The manager's
  own check stays as a second line for a dead supervisor. `CommandRule.max_runtime` still applies to `run_command` only.
- Windows: the supervisor is created suspended, put into the host's job object and resumed; the command is created
  suspended, put into the supervisor's job object and resumed. A grandchild cannot be started before the job object
  knows its parent. If the command cannot be put into a job object (for example a job object that forbids nesting), the
  supervisor says so in the job output and falls back to `taskkill /T`, which can miss a child whose parent already ended.
  A process that cannot be resumed is killed, never left suspended: a command is recorded as not started (exit 127), and
  a supervisor that cannot be resumed makes `start` raise `RuntimeError`.
- When the time limit and the command's own end come together, whichever is recorded first stays. A command that ends in
  the same instant as the limit, before its exit code is written, is recorded as timed out.
- Work folder: every job runs in its own folder made with `tempfile.mkdtemp` (`JobManager(workdir_root=...)` chooses
  where), outside the state folder. When the job ends an empty folder is removed; a folder with files is kept and the
  record shows `leftover` (path, file count); `JobManager.clean_workdir(job_id)` removes it on request. Nothing is
  removed silently. Before, jobs ran inside the state folder (`jobs/`), next to their own `.json`, `.exit` and `.out`.
  Limit: an empty folder that something still holds when the job ends is recorded as `busy`; it is not tried again
  by itself.
- A path-shaped argument (or the value of `--x=value`) that points into the jobs folder is refused when the job is
  started: absolute, relative with `..`, through a link, and with another letter case on Windows. This is a check on
  arguments, not a sandbox: an allowed program that builds a path itself is not stopped by it.
- Jobs started before this change keep running as they were: their folder is the old one (inside the state folder),
  their supervisor has no limit of its own, so the manager's check is what stops them. A restart still marks a job whose
  process is gone as `lost`; nothing starts a job a second time.
- `run_command` / `run_command_read`: output is no longer limited only after the command ends. The size of the output
  file is looked at every 25 ms; past `CommandPolicy(max_output=...)` (default 16 MiB) the process tree is stopped and
  `OutputLimitError` is raised (the effect of a command that is not read-only is then unknown, like after a timeout).
  Before, such a command ran to its end or its time limit and the result was cut. Hosts that print more than 16 MiB from
  a read-only command now get an error: raise `max_output` or narrow the command. The size is looked at between polls, so
  a fast writer can pass the limit by what it writes in 25 ms.
- Fix: the end of a large output is the real end (before, only the first 4 MiB were read, so the tail of a bigger output
  was not the tail).

### Behaviour change (approved): a tool with `readonly=False` must declare its kind
- Before: `ToolSpec(..., readonly=False)` with the default kind `"read"` was accepted. The approval rules go by kind, so
  such a tool escaped the "asked every time" rule for exec, write, delete, send, pay, publish and share.
- Now: `ToolRegistry.register` refuses it with an error that shows the declaration:
  `ToolSpec(..., readonly=False, kind="write")` (write | delete | send | pay | exec | publish | share).
- Hosts: a host that registers its own `readonly=False` tools without a kind fails at registration, not at the first call.
  Add the kind that says what the tool changes. Tools shipped in this package, the examples and MCP tools already
  declare a kind; one test helper that did not was fixed.

### Behaviour change (approved): "allow for this session" is not given to tools that change something
- Before: one "session" answer for a tool (say `run_command`) allowed every later call of that tool in the conversation,
  with any arguments, although the tool text says each call is approved by a person.
- Now: tools of kind exec, write, delete, send, pay, publish or share (`CONFIRM_KINDS`) are asked about on every call.
  A "session" answer is treated and logged as "once"; a session grant stored earlier is ignored for them; the console's
  approval card no longer offers the choice for them. Other tools keep the session choice.
- Fix: when a paused run is resumed, the answer of `gate.record()` is now checked. With `audit_required=True` and an
  audit file that cannot be written, a resumed call is refused instead of run unrecorded.

### Behaviour change (approved): `GoalLoop.continue_` with `plan=`
- Before: a goal continued after a wait or a finished round got only its stored next-step request. The plan board that
  the host passed as `GoalLoop(plan=...)` was not mentioned again.
- Now: when `plan` is set, the still-open plan steps of that session are appended to the continuation request
  (`plan.open_text(session)`; nothing is added when no step is open).
- Hosts that do not pass `plan=` are not affected. A host that does pass it sees one more block of text in each
  continuation request, and this can change what the model does next.

### Added: console option `web.citation_gate` (off by default)
- New setting `web.citation_gate`. It acts only when `web.enabled` is on (the main switch turns it off again, like `auto_allow`) and
  only for a request with the "답변 검증" box checked. The console then adds `web_citation_gate` after `promise_gate`. An answer that
  cites a web address nobody gave the model gets the existing single revision; the model is told which address.
- An address that was already in the conversation counts as "mentioned" (passes with the snippet-only note, nothing was opened): what
  the person wrote (earlier turns included) and what tools other than `web_search`/`web_fetch` returned. Revision requests are skipped
  (`goal.REVISION_ASK_HEAD`), and the set is taken before any revision. Limit: an address planted in a non-web tool result passes.
- A rejected answer shows its body, then `[검증 안 됨]` and the unconfirmed addresses; the banner shows a fixed sentence without
  addresses. The stored conversation turns keep the model's own text.
- New log `<settings stem>.webgate.jsonl`, one line per checked answer while the option is on: time, final status, revisions, whether the
  gate failed, unconfirmed count at the first failure, model calls, `rejected_by` (gate | verify | none). No addresses, answers, queries or
  conversation ids. A write failure is noted once and the answer is still shown.
- Library: `seen_in_messages(messages)`; `cited(..., mentioned=)`, `web_citation_gate(..., mentioned=)`, `final_text(..., mentioned=)`
  (default: no change for existing callers; `cited()` now also returns a `mentioned` list, empty by default).

### Added: web fetch receipts and a web-citation gate (opt-in library functions)
- `WebTools.receipts(session)`: one row per address the session got from `web_search` or tried to open with `web_fetch`:
  state `search_only`, `fetched` or `failed`, and for a fetch the HTTP status, the number of characters given to the model,
  whether the page was cut and the SHA-256 of exactly that text. No page text is kept. A later search hit never turns a
  `fetched` receipt back into `search_only`.
- `WebTools.cited(answer, session)` and `web_citation_gate(web, session)`: a GoalLoop / VerifiedAgent gate that sends an answer back
  when it cites a web address this session never got from a search or opened (made up or from memory), and passes an address seen
  only as a search hit with a note that the page was not opened. It checks where an address came from, not whether the page
  supports the sentence next to it. It is not wired into the web console's loop by default; a host adds it like
  `ground.support_gate`.
- Citation matching treats other spellings of one page as the same page (trailing `/`, http/https, `#fragment`, tracking
  parameters such as `utm_*`, percent-encoded ordinary characters, default port, an address written without a scheme such as
  `example.com/path`); `www.`, path case, `%2F`, other query values and other ports count as different pages. What `web_fetch`
  may open is still decided by the exact address and is not loosened. If receipts are written to a file, strip or mask the
  query string of each address first.
- The gate's retry limit is `VerifiedAgent.max_revisions`; repeating an invented address ends as `rejected` with a
  `[web-citation] ...` issue.
- A leading `www.` no longer makes a cited address a different page (the `web_fetch` decision is unchanged and still exact).
- `final_text(result, web)`: for a `VerifiedAgent` result that ended `rejected` by `web_citation_gate`, returns the answer
  followed by the unconfirmed addresses and the mark `[검증 안 됨]`; every other result is returned unchanged. Hosts call it;
  the console does not yet.
- Receipts live in memory per session (at most 500 addresses, 256 sessions) and are lost on restart.

### Added: public web tools (opt-in, all off by default)
- `web_search` and `web_fetch` (`webtools.py`), registered by the web console only when the new settings section `web` is on.
  `web_search` goes through KB Finder's web search (the service `kb_web_search` uses), so it needs KB Finder and its web
  switch. `web_fetch` has its own switch.
- Everything that leaves the machine is masked first: personal data, secrets, private IP addresses, internal host names,
  file paths, long hex ids and token-like strings, and the operator's own terms (`web.internal_terms`). Nothing is sent when too
  little of the query is left, when masking is not stable, or when KB Finder's prepared query would still change. What was masked
  (kinds and counts, never the text) goes to the settings change log; if that cannot be written, nothing is sent.
- `web_fetch` only opens an address that appeared in the SAME session's search results, or whose host is on `web.allow_domains`.
  An address the model wrote itself loses its query string and fragment and has its path masked. Links inside fetched pages are
  never added. Text the user typed into the chat is not visible to a tool, so such an address is opened only if its domain is on the list.
- `web.auto_allow` lets the console run the two tools without a person approving each call; the gate still records
  "approved:once" in the audit log, the switch is read at the moment of the call, and the manual `kb_web_prepare` / `kb_web_search`
  pair keeps asking a person.
- `netsafe.py`: the address check and pinned connections of the webhook sink moved here (`lacore.notify` still exports the old
  names), plus refusal of addresses parsers read differently (user info, backslash, numeric hosts, odd ports) and a `fetch` that
  re-resolves and re-pins every redirect hop, sends no cookies or credentials and stops at a size and time limit.
- Settings page: a "공개 웹 도구" card with the three switches and two text boxes (allowed domains, internal terms).
- Not verified here: a live search or fetch from this PC (only fake servers were used), and whether the real KB Finder accepts the
  masked query. A direct connection ignores a system proxy.

### Changed
- 설정 검증 오류 문구 한국어화(CLI 포함): the messages of `settings.py` are now Korean. They are also printed by the
  `accept`, `agentbench` and `bench` command lines, not only by the web console; no code or script matches them by text.
  Names, values and library-level errors (model server, MCP, KB Finder service) are unchanged.
- A settings file with an unknown section is still refused; the message now says which sections and that the way out
  is to delete them from the file or to pass another file with `--settings`.
- `python -m lacore.webui` only starts the console when run as a program; importing `lacore.webui.__main__` no
  longer starts it.
- Web console: the refusals and errors the page shows are Korean. What the MODEL reads stays English: the text a
  KB Finder tool returns after its switch was turned off is now the constant `KB_SWITCHED_OFF` and is pinned in
  `tests/golden/prompt_surface.json` through the new `EXPLICIT` list in `tests/test_prompt_surface.py`
  (listed by name, so its length does not matter).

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
