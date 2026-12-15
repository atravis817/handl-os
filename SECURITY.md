# Security Policy

Report vulnerabilities **privately** to the Handl owner (do not open public
issues). Include steps to reproduce and the affected endpoint. We aim to
acknowledge within 3 business days.

**The current-state security document is [`docs/SECURITY.md`](docs/SECURITY.md)**
(controls, residual risks, disclosure contact, bandit triage). This root file is
only a pointer so GitHub's security policy and scanners find it.

Historical finding log (HSEC-01…13): `SECURITY_KIT_HANDL.md`.

Operational rules: never set `HANDL_DEV_MODE` in production; set
`HANDL_ADMIN_EMAIL` (private), `HANDL_ADMIN_PASSWORD`, `HANDL_ADMIN_TOKEN`,
`HANDL_SESSION_SECRET`, `HANDL_TOKEN_KEY`; rotate on any suspected exposure
(`docs/SECRET_ROTATION.md`).
