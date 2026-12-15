# Deploying Handl (Railway volume + SQLite)

Handl stores all durable state in one SQLite database under `HANDL_DATA_DIR`
(default `~/.handl`). Without a persistent volume, every deploy wipes tenants,
pipelines, sessions, and billing mappings.

## Railway volume

1. In the Railway service, add a **Volume** and mount it at `/data`.
2. Set the service variable `HANDL_DATA_DIR=/data`.
3. Optional off-box backup (S3/R2). Without these, local snapshots still run and `/owner` warns:
   - `HANDL_BACKUP_S3_BUCKET`
   - `HANDL_BACKUP_S3_REGION`
   - `HANDL_BACKUP_S3_ACCESS_KEY_ID`
   - `HANDL_BACKUP_S3_SECRET_ACCESS_KEY`
   - `HANDL_BACKUP_S3_ENDPOINT` (for R2/MinIO; leave empty for AWS)
4. Keep `HANDL_ADMIN_TOKEN`, `HANDL_SESSION_SECRET`, `HANDL_STRIPE_WEBHOOK_SECRET` as Railway secrets.

## Boot check

On start, Handl writes a probe file into `HANDL_DATA_DIR` and **refuses to boot**
if the path is missing or read-only (typical symptom of a missing Railway volume).

## Migrations

Schema changes are versioned in `schema_migrations` (`handl_backend/db.py`).
They run automatically on first connection; no manual SQL is required on deploy.

## Notes

- Never point `HANDL_DATA_DIR` at a path without a volume in production.
- Backups land in `$HANDL_DATA_DIR/backups/` (last 14 kept) and upload to S3/R2 when configured.
