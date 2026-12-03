# NOTICE

lacore is an original implementation released under the MIT License.

No source code, prompt strings, schema/field names, or identifiers were copied from
other projects. The design was informed, at the level of *ideas and published
behavior*, by studying these open-source agent projects:

| Project | License | Use |
|---|---|---|
| hermes-agent (Nous Research) | MIT | design ideas |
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
