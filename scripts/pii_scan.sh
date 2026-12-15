#!/usr/bin/env bash
# Fail when known PII / client-identity patterns appear in the working tree.
# All patterns live OUTSIDE the repo in ~/.config/handl/pii_terms.txt
# (one grep pattern per line, # comments allowed) so this file never contains
# the terms it searches for (acceptance Gate 1 forbids them in tree/history).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

SELF_BASE="pii_scan.sh"
TERMS_FILE="${HOME}/.config/handl/pii_terms.txt"

if [[ ! -f "$TERMS_FILE" ]]; then
  echo "pii_scan: terms file missing at $TERMS_FILE (kept outside the repo)" >&2
  exit 2
fi

patterns=()
while IFS= read -r line || [[ -n "$line" ]]; do
  [[ -z "${line// }" ]] && continue
  [[ "$line" =~ ^[[:space:]]*# ]] && continue
  patterns+=("$line")
done < "$TERMS_FILE"

if [[ "${#patterns[@]}" -eq 0 ]]; then
  echo "pii_scan: terms file has no patterns" >&2
  exit 2
fi

hits=0
for pat in "${patterns[@]}"; do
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

echo "pii_scan: OK (${#patterns[@]} patterns, no hits)"
exit 0
