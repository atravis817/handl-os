#!/usr/bin/env bash
# Fail when known PII / client-identity patterns appear in the working tree.
# Generic patterns always run; optional extra terms live outside the repo at
# ~/.config/handl/pii_terms.txt (one pattern per line, # comments allowed).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

SELF_BASE="pii_scan.sh"
EXTRA_FILE="${HOME}/.config/handl/pii_terms.txt"

# Generic patterns only for CI (no personal terms in-repo).
PATTERNS=(
  '914[- .)]*[0-9]{3}'
  'REDACTED_PATTERN'
  'REDACTED_CLIENT'
  'REDACTED_NAME'
  'REDACTED_CLIENT'
)

if [[ -f "$EXTRA_FILE" ]]; then
  while IFS= read -r line || [[ -n "$line" ]]; do
    # skip blanks and comments
    [[ -z "${line// }" ]] && continue
    [[ "$line" =~ ^[[:space:]]*# ]] && continue
    PATTERNS+=("$line")
  done < "$EXTRA_FILE"
fi

hits=0
for pat in "${PATTERNS[@]}"; do
  # Text files only; skip VCS, deps, the scanner itself, and binary dirs.
  found="$(grep -RInI \
    --exclude-dir=.git \
    --exclude-dir=node_modules \
    --exclude-dir=.playwright-cli \
    --exclude-dir=.mimocode \
    --exclude="$SELF_BASE" \
    -E "$pat" . 2>/dev/null || true)"
  if [[ -n "$found" ]]; then
    echo "PII pattern hit: $pat" >&2
    echo "$found" >&2
    hits=$((hits + 1))
  fi
done

if [[ "$hits" -gt 0 ]]; then
  echo "pii_scan: FAILED ($hits pattern(s) matched)" >&2
  exit 1
fi

echo "pii_scan: OK (${#PATTERNS[@]} patterns, no hits)"
exit 0
