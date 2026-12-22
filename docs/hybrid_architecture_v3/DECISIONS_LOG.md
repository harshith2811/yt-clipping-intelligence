# Decisions Log (Architecture V3.1)

| Date | Decision | Alternatives Considered | Reason |
|---|---|---|---|
| 2026-11-23 | Standalone `ytc_protocol` extraction | Monolithic in-tree contract imports | Clean decouple of cloud and edge without any legacy media/orchestration imports, enabling zero-dependency cloud builds. |
| 2026-11-23 | Dotted capability strings (`^[a-z0-9]+(\.[a-z0-9_]+){1,5}$`) | Enums or ad-hoc strings | Allows dynamic extensible plugin ecosystem (e.g. `render.h264.nvenc`, `render.davinci`, `exec.command.blender`) without database schema updates. |
| 2026-11-23 | Monotonic lease fencing with `FOR UPDATE OF j SKIP LOCKED` join | Separate query or advisory locking | Guaranteed serializability with zero lock contention across concurrent workers. |
| 2026-11-23 | Token vault iteration count fixed at 600,000 | 100,000 iterations (earlier draft) | Adheres to modern OWASP / NIST PBKDF2 recommendations for AES-256 key derivation. |
| 2026-11-24 | Approval travels as a `PublishIntentGrant` (artifact + metadata SHA-256) inside a fenced claim | Separately signed approval token | The channel is already device-authenticated; the edge re-hashes the file and metadata before sending anything. |
| 2026-11-24 | Publish results derived from durable local state; lease loss while `PUBLISHING` becomes `RECONCILE_REQUIRED` | Trust the step result; retry | Prevents duplicate public posts. |
| 2026-11-24 | `CommandInputs` carries no argv; command lines live in the node's `backends.toml` | argv in job payloads | A job payload must not be able to run arbitrary programs. |
| 2026-11-24 | Official NuGet Python 3.11.9 instead of the embeddable zip | Embeddable zip | The embeddable zip lacks `venv` and `pip`. |
| 2026-11-24 | Edge lock generated with Python 3.11 on Windows | Resolve on any version | A 3.12-resolved lock misses 3.11 dependencies and the install fails closed. |
| 2026-11-24 | Scheduled task starts at logon; at boot only when installed elevated | Always at boot | Boot triggers cannot be registered without elevation. |
| 2026-11-24 | CI runs `python -m pytest -o addopts= tests packages` | Plain `pytest` | `pytest.ini` `addopts` ignores the cloud and gate suites. |
