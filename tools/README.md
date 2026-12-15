# tools/

Local integration-app scaffolding for Handl (Salesforce connected app, HubSpot app).

- Set `HANDL_CONTACT_EMAIL` (and `HANDL_SF_CONSUMER_KEY` when publishing a connected app) instead of hardcoding personal values.
- Never commit `node_modules/` or real OAuth client secrets. Client credential JSON lives outside this repo at `~/.config/handl/oauth-apps/` (mode 0600).
