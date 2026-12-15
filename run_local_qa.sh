#!/bin/sh
# Local QA instance of Handl (throwaway data dir, dev mode: codes returned to client). NEVER use in production.
export HANDL_DATA_DIR="${HANDL_DATA_DIR:-/tmp/handl-qa}"
export HANDL_ADMIN_TOKEN="qa-admin-token-local"
export HANDL_ADMIN_PASSWORD="qa-admin-pass-local"
export HANDL_ADMIN_EMAIL="qa-admin@handl.local"
export HANDL_SESSION_SECRET="qa-session-secret-local"
export HANDL_ALLOWED_ORIGIN="http://127.0.0.1:8099"
export HANDL_DEV_MODE=1
export HOST=127.0.0.1 PORT=8099
exec python3 -u "$(dirname "$0")/handl_backend/server.py"
