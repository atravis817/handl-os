# handl-os — Name posture

**Product name: `handl-os`** (owner decision, 2026-12-14). Use this spelling in
all brand-facing copy: README, product sheet, pilot offer, feature matrix, data
room, demo package, buyer emails, and listings.

## Domain

| Item | State |
|---|---|
| Preferred domain | **handl-os.com** |
| Status | **Pending owner registration** — available at ~$15/yr at a major registrar (availability swept 2026-12-14; also free then: `handl-os.app`, `.dev`, `.ai`, `.io`) |
| Who registers | **Owner**, with the owner's own payment card |
| Until registered | Listing and demo run on the Railway URL; sending stays mock or unbranded |

Setup after registration (DKIM/SPF/DMARC, app CNAME) is in
[DNS_SENDING_DOMAIN.md](DNS_SENDING_DOMAIN.md).

## Trademark

**Clearance pending.** The mark is unregistered; "Handl" alone is weak and
crowded. Before the name is invested in beyond the drop (ad spend, paid
listings, packaging):

1. Owner runs a **TESS** (USPTO) search on `handl-os` and close variants.
2. Counsel reviews the search and the name for class 9 / class 42 / class 35
   conflicts (buyer/owner action — not done in this repository).
3. File only after counsel advises. Until then, treat `handl-os` as a working
   product name that can be rebranded.

## What does NOT change

Code and module names stay as they are — do not rename packages, env vars, or
identifiers for branding:

- Python package / imports: `handl_backend`, `stale_pipeline`, `token_seal`, …
- Env vars: `HANDL_*` (e.g. `HANDL_DATA_DIR`, `HANDL_ADMIN_TOKEN`)
- Data dir: `HANDL_DATA_DIR` / `~/.handl`
- Legal entity and signed docs may still say "HANDL OS" until counsel
  standardizes them at transfer
- Logos (`handl_logo.png`, `handl_logo_desktop.png`) and filenames

## Copy style

- Product name in running text: **handl-os** (lowercase, hyphen)
- In titles: `# handl-os — <document>`
- Never "HandlOS", "Handl OS", or "HANDL OS" in new brand-facing copy
- Service slug in `/health` remains `handl-backend`; Docker image tags may say
  `handl-os` as a name, which is fine
