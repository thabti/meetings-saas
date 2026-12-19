#!/bin/sh
# Copy notes between this Mac and the Cloud Run bucket. Never deletes anything on either side
# (no --delete-unmatched-destination-objects) and never replaces a newer file with an older one (-u).
#   up:   ~/Documents/Meetings -> gs://$GCS_BUCKET/Meetings   (notes, summaries, your ticks)
#   down: the cloud's own outputs   -> this Mac   (its AI summaries/actions and its ticks, actions-cloud.jsonl)
set -eu
cd "$(dirname "$0")/../.."
set -a; . deploy/.env; set +a
SRC="${MEETING_NOTES_DIR_LOCAL:-$HOME/Documents/Meetings}"
DST="gs://$GCS_BUCKET/Meetings"
P="--project=$GCP_PROJECT"
case "${1:-both}" in
  up|both) gcloud storage rsync "$SRC" "$DST" -r -u $P --exclude='(^|/)\.DS_Store$|\.lock$|Digests/state/(actions|annotations|projects|briefs|owners)-cloud\.jsonl$|Digests/chat/chat-cloud\.jsonl$' ;;
esac
case "${1:-both}" in
  down|both)
    for d in Digests/actions Digests/data; do
      mkdir -p "$SRC/$d"
      gcloud storage rsync "$DST/$d" "$SRC/$d" -r -u $P
    done
    # only the cloud writes the *-cloud.jsonl logs (append-only), so the bucket copy is always the complete one
    mkdir -p "$SRC/Digests/state"
    for f in state/actions-cloud.jsonl state/annotations-cloud.jsonl state/projects-cloud.jsonl state/briefs-cloud.jsonl state/owners-cloud.jsonl chat/chat-cloud.jsonl; do
      mkdir -p "$SRC/Digests/$(dirname $f)"
      gcloud storage cp "$DST/Digests/$f" "$SRC/Digests/$f" $P 2>/dev/null || true
    done
    ;;
esac
