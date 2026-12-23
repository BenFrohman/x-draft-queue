#!/usr/bin/env bash
# 30-second offline dry run of GBS Playbook 07: X Draft Queue.
# No network, no tokens, nothing posted. Writes only into a temporary folder.
set -euo pipefail
cd "$(dirname "$0")/.."
WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT
NOW="2026-12-22T12:00:00Z"

echo "== 1. Dry run: ingest + lint + export (nothing written to a queue)"
python3 scripts/x_draft_queue.py run \
  --topics examples/topics.json --input examples/sample-signals.json \
  --voice examples/voice_profile.json --drafts examples/sample-drafts.json \
  --out "$WORK/run" --state "$WORK/state.json" --now "$NOW"

echo
echo "== 2. Write the drop manifests and record history"
python3 scripts/x_draft_queue.py run \
  --topics examples/topics.json --input examples/sample-signals.json \
  --voice examples/voice_profile.json --drafts examples/sample-drafts.json \
  --out "$WORK/run" --state "$WORK/state.json" --now "$NOW" --write
ls "$WORK/run/drops"

echo
echo "== 3. Second run: the same signals and drafts are not repeated"
python3 scripts/x_draft_queue.py ingest --topics examples/topics.json \
  --input examples/sample-signals.json --state "$WORK/state.json" --now "$NOW" --json \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print("candidates:", d["counts"]["candidates"]); [print("  rejected", r["id"], "-", r["reason"]) for r in d["rejected"]]' || true

echo
echo "== 4. Drafts that break the guardrails are rejected"
python3 scripts/x_draft_queue.py lint examples/sample-drafts-rejected.json --voice examples/voice_profile.json || true

echo
echo "Done. Hand a drop to the approval pop-up with:"
echo "  python3 <x-carousel-publisher>/scripts/x_queue.py --queue my-queue --add drops/<draft>.json"
