# Security Policy

Report vulnerabilities privately to the Handl owner (do not open public issues).
Include steps to reproduce and affected endpoint. We aim to acknowledge within 3 business days.

Operational rules: never set `HANDL_DEV_MODE` in production; set `HANDL_ADMIN_EMAIL` (private),
`HANDL_ADMIN_PASSWORD`, `HANDL_ADMIN_TOKEN`, `HANDL_SESSION_SECRET`; rotate on any suspected exposure.
See `SECURITY_KIT_HANDL.md` for the current findings and gates.

## Bandit triage (2026-12-14, marketability Phase 2 gate)

`bandit -q -r handl_backend -x handl_backend/test_handl.py -ll` reports 22 findings
(15 medium / high severity classes). All triaged as justified; none are exploitable
in this codebase:

| Issue | Count | Why it is not a finding here |
|---|---|---|
| B608 hardcoded SQL expressions | 11 | f-strings interpolate **code-controlled identifier fragments only** (column-presence shims like `dry_sel = "dry_run" if ... else "0"`, and `sbx_sql = " AND sandbox = 1"`). All *values* are bound with `?` placeholders and parameters. No user input reaches query text. One source of truth: keep identifiers in code constants, never derive them from request data. |
| B310 urlopen scheme audit | 10 | `urllib.request.urlopen` calls target https provider endpoints (LLM, OAuth token endpoints, Resend) derived from env configuration, not request input. No `file:` scheme is reachable. If a user-controlled URL ever reaches urlopen, add an explicit `https://` scheme check first. |
| B104 bind all interfaces | 1 | `server.py` binds `0.0.0.0` only when `PORT` is set (Railway/container requirement); the local default is `127.0.0.1`. Intentional. |

Re-run after any new dynamic SQL or urlopen call site. A B608 whose identifier
comes from request data, or a B310 whose URL does, is a real finding — fix it,
do not extend this table.
