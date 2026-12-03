# Host adapter templates (MIT, no host code)

These are starting points for wiring lacore into a host. They contain no host code (see docs/DESIGN.md section 2,
rule 3): copy a template into the host repository and adapt it there.

* `sync_flask.py`   - synchronous hosts (Flask/threads): one shared `AdaptiveAgent`, per-request session id,
                      streaming via a generator, approval hand-off through `needs_approval` + `resume`.
* `async_fastapi.py` - asynchronous hosts: `arun` / `aresume`, cancellation when the client disconnects.

Rules every adapter must follow: pass a per-USER `session_id` (never the default), keep the registry
read-only unless the host opts in, store `resume_state` server-side (it is signed but contains the pending
calls), and share one `state_key` between workers that may resume each other's runs.
