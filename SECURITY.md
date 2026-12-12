# Security Policy

Report vulnerabilities privately to the Handl owner (do not open public issues).
Include steps to reproduce and affected endpoint. We aim to acknowledge within 3 business days.

Operational rules: never set `HANDL_DEV_MODE` in production; set `HANDL_ADMIN_EMAIL` (private),
`HANDL_ADMIN_PASSWORD`, `HANDL_ADMIN_TOKEN`, `HANDL_SESSION_SECRET`; rotate on any suspected exposure.
See `SECURITY_KIT_HANDL.md` for the current findings and gates.
