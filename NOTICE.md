# NOTICE

lacore is an original implementation released under the MIT License.

No source code, prompt strings, schema/field names, or identifiers were copied from
other projects. The design was informed, at the level of *ideas and published
behavior*, by studying these open-source agent projects:

| Project | License | Use |
|---|---|---|
| hermes-agent (Nous Research) | MIT | design ideas |
| Orca (Lovecast Inc.) | MIT | design ideas |
| deepseek-harness (DeepSeek) | MIT | design ideas |
| OpenBot (CopilotKit) | MIT | design ideas |
| paseo | Apache-2.0 | design ideas only |
| herdr | Apache-2.0 | design ideas only |
| OpenGrok (Oracle) | CDDL-1.0 | none; possible external REST integration only |
| openmuse | no license file | concepts only; no reuse |
| openclaw (https://github.com/openclaw/openclaw, commit ec37fc66b11eb589d4844adb670c5ec58aec3989) | MIT | design ideas |

Acknowledging them is a courtesy, not a license requirement, because no covered
expression was reproduced. If code from any of them is ever incorporated, its license
terms and notices must be added here first.

## Ideas adopted in the 2026-12 modules

- Goal judge loop, completion gates before the final answer, post-answer review that proposes memory/skills: informed by hermes-agent (MIT) files hermes_cli/goals.py, agent/turn_stop_gates.py, agent/background_review.py.
- Repeated identical tool call detection and weighted hybrid retrieval: informed by openclaw (MIT) tool-repeat-guard.ts and hybrid.ts at the commit above. Other openclaw behaviour was known only from summaries.
- Independent verification questions: Chain-of-Verification, Dhuliawala et al., arXiv:2309.11495.
- Reciprocal rank fusion: a published information-retrieval technique.
- Papers on skill pruning found by search (Skill-Pro, D2Skill, Ratchet): not read in detail, nothing taken, code licences not checked.
- Optional dependency: pypdf (BSD-3-Clause), only for PDF attachments; not bundled.
- Optional dependency: xlrd (BSD), only for legacy .xls attachments; not bundled.
- Qdrant (Apache-2.0): only its public REST API is called; no code or client library is included.

## Ideas adopted in the 2026-12-08/09 reference reviews (design only, nothing copied)

| Project | License | Ideas informing lacore modules |
|---|---|---|
| Open WebUI (open-webui/open-webui, commit f8e9e6c) | custom BSD-3 with a branding clause: design ideas only, no code or branding reused | tolerant tool-argument parsing and orphan-tool-result handling (`tools.py`, `resume.py`); scheduled automations that re-check authority at run time and refuse unattended approvals, webhook token triggers, per-target notification isolation (`automation.py`, `trigger.py`, `notify.py`); non-idempotent calls are not replayed after an ambiguous failure (`sidefx.py`, `mcp.py`); bounded tool timeouts (`settings.py`) |
| AI-Harness (yjj3019, MIT, commit 4e14263) | MIT | intent-before-send ledger with an UNKNOWN state and no automatic retry (`sidefx.py`); null instead of zero for empty evaluation sets (`evalkit.py`) |
| skill-myway (yjj3019, Apache-2.0, commit 8530818) | Apache-2.0 | reconcile-before-retry for external writes (`sidefx.py`); "external content is data" fencing of event payloads (`automation.py`) |
| dsh-tui (tomowang, MIT, commit bae321d) | MIT | terminal-safe text handling (`textsafe.py`) |

These reviews were read through summaries produced by sub-agents; see docs/OPEN_WEBUI_REVIEW_2026-12-08.md,
docs/REFERENCE_REPOS_REVIEW_2026-12-09.md and docs/ACTIVE_AGENT_REVIEW_2026-12-09.md for what was and was not read.

## Ideas adopted from the n8n review (2026-12-09; design only, nothing copied)

| Project | License | Ideas informing lacore modules |
|---|---|---|
| n8n (n8n-io/n8n, commit 5a891335) | Sustainable Use License (not open source; `.ee.` files are not licensed for reuse and were not read) | per-call tool time limit and read-only retry (`tools.py`); crash counting with quarantine of a job that keeps killing its host, run history with rotation, duplicate-event suppression by idempotency key (`automation.py`, `trigger.py`); bounded line size on MCP stdio (`mcp.py`) |

The n8n reading was done through summaries produced by sub-agents; see docs/N8N_REVIEW_2026-12-09.md for what was and was not read.

## Ideas adopted from the openclaude review (2026-12-09; design only, nothing copied)

| Project | License | Ideas informing lacore modules |
|---|---|---|
| openclaude (Twigpine/openclaude, commit bd27cfb) | derived from proprietary code; MIT applies only to contributors' own changes. Read at the user's explicit choice; design ideas only, no code, names, prompts or strings reused | tool-list refresh on a server's change notice through the same screening gates (`mcp.py`); keeping the full text of a cut tool result recoverable (`tools.py`, `loop.py`); stopping futile summarization after repeated no-gain compactions (`loop.py`); not retrying when the server's Retry-After exceeds the cap (`client.py`); single-flight review and wiring a learning reviewer to finished jobs (`learn.py`, `automation.py`) |

The openclaude reading was done through summaries produced by sub-agents; see docs/OPENCLAUDE_REVIEW_2026-12-09.md for what was and was not read.

## Ideas adopted from the bot-gateway review (2026-12-17; design only, nothing copied)

- Conversational gateway (`gateway.py`): session key per chat/thread/participant, one-time pairing codes approved by an owner (hash-only storage, expiry, per-user rate limit, lockout), a bot-to-bot hop and window budget, control commands that bypass the busy queue, queue/interrupt busy modes, a persisted mute, 24 h duplicate suppression, no message text in logs: informed by hermes-agent (MIT) files gateway/session.py, gateway/pairing.py, gateway/bot_loop_guard.py, gateway/run_busy.py, gateway/chat_mute.py, plugins/platforms/telegram/update_admission.py.
- Reply where the bot was woken, other people's words fenced as data, group addressing by mention or reply (forum topic roots excluded), Telegram long polling with a persisted offset, 409/401 halts and retry-then-skip of a failing update: informed by Orca (MIT) files src/cli/skills/guides/orca-cli/references/bots.md, src/main/telegram/telegram-poller.ts, src/main/telegram/telegram-addressing.ts, src/main/telegram/telegram-format.ts.
- Command allow-list (`commands.py`): argv-only commands matched against host-declared rules, no inherited secret environment, private temp output, process-tree kill on timeout: informed by deepseek-harness (MIT) docs/defensive-patterns/general.md. No code adopted.
- Long-running jobs (`jobs.py`): job id, status/output/cancel tools and a completion wake-up, informed by deepseek-harness (MIT) job handling and hermes-agent (MIT) background-process notifications. Written fresh; no code adopted.
- Steering (`AgentLoop(inbox=)`, `Gateway(busy="steer")`): a message sent while a task runs joins its next request, and falls back to the queue when it cannot: informed by hermes-agent (MIT) gateway/run_busy.py and deepseek-harness (MIT) agent.inject(). Written fresh; no code adopted.
- Tool guard (`toolguard.py`): short cache, single flight and a circuit breaker with one half-open test call for read tools: the general pattern, written fresh; no code adopted.
- Per-requirement completion judging (`Contract.requirements`): judging each requirement instead of the goal as a whole, from the general principle that enough documents is not a met requirement; written against this repository's judge structure; no code adopted.
- Documentation discipline reviewed (commands without a model turn, fail-closed approval, stated known limitations): deepseek-harness (MIT) docs/architecture.md, packages/experimental/webhook/README.md. No code adopted.

## Ideas adopted for the public web tools (2026-12-21; design only, nothing copied)

| Project | License | Ideas informing lacore modules |
|---|---|---|
| hermes-agent (NousResearch/hermes-agent, commit 06b6d740e70a81d85aa00f40cf97ad8e4d095fcd) | MIT (Nous Research, 2025) | refusing addresses that parsers read differently and numeric hosts; re-resolving and re-validating at connect time; cutting oversized page text and short-circuiting binary results (`netsafe.py`, `webtools.py`) |
| oh-my-hermes (rlaope/oh-my-hermes, commit 7dcb0f2177b37b5794c4f8851369edacf283359f) | MIT (oh-my-hermes contributors, 2026) | per-session caps on search and fetch calls; searched-results-are-data fencing (`webtools.py`). Fetch receipts and citation checks were read but are not part of this change |
| Open WebUI (open-webui/open-webui, commit 8f8ff29b4c6e869049ccc915b2d73ab5ff3f03d4) | custom BSD-3 with a branding clause: design ideas only, no code or branding reused | an agent-callable search tool plus a page-fetch tool whose fetch passes an address-safety check (`webtools.py`) |
| Orca (stablyai/orca, commit 934270b5e7e6bba8aeb32f9ec92b47cc63bf6016) | MIT (Lovecast Inc., 2026) | the principle that a restriction is enforced where the tool is called and not by asking the model, and that the model is never handed the real credential; bot code was read as file headers only (no code taken) |

The 2026-12-21 reading used sub-agent inventories plus the lead model's own reading of the files named in docs/WEB_TOOLS_2026-12-21.md.
- Chat approvals (`approvals.py`): escaping characters that cannot be seen, and offering only refusal when the whole request
  cannot be shown, follow the behaviour of hermes-agent (MIT, commit 06b6d740e70a81d85aa00f40cf97ad8e4d095fcd)
  agent/redact_approval_display.py and gateway/run_turn_runner_approval_text.py; answering every pending call only on an
  explicit "all" follows gateway/slash_commands.py there. Written fresh; no code or message wording adopted. The set of
  blank-printing characters is the same as hermes-agent's: it is the Unicode Default_Ignorable_Code_Point property plus
  U+2800.
