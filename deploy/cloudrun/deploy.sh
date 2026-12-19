#!/bin/sh
# Build and deploy the dashboard to Cloud Run, private behind IAP (only ACCESS_EMAIL can open it).
# Reads deploy/.env (copy deploy/env.example). Safe to re-run: it only creates what is missing and adds a secret version when a value changed.
set -eu
ROOT=$(cd "$(dirname "$0")/../.." && pwd)
cd "$ROOT"
[ -f deploy/.env ] || { echo "Copy deploy/env.example to deploy/.env and fill it in first."; exit 1; }
set -a; . deploy/.env; set +a
P="--project=$GCP_PROJECT"
SA="meetings-run@$GCP_PROJECT.iam.gserviceaccount.com"

echo "== APIs"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com \
  secretmanager.googleapis.com iap.googleapis.com $P

echo "== Bucket gs://$GCS_BUCKET"
gcloud storage buckets describe "gs://$GCS_BUCKET" $P >/dev/null 2>&1 || \
  gcloud storage buckets create "gs://$GCS_BUCKET" --location="$GCP_REGION" --uniform-bucket-level-access $P

echo "== Service account $SA"
gcloud iam service-accounts describe "$SA" $P >/dev/null 2>&1 || \
  gcloud iam service-accounts create meetings-run --display-name="Meetings dashboard" $P
gcloud storage buckets add-iam-policy-binding "gs://$GCS_BUCKET" \
  --member="serviceAccount:$SA" --role=roles/storage.objectUser $P >/dev/null

echo "== Secrets"
SECRETS=""
for NAME in CODEX_API_KEY ANTHROPIC_API_KEY CLAUDE_CODE_OAUTH_TOKEN; do
  eval VAL=\${$NAME:-}
  [ -n "$VAL" ] || continue
  SID="meetings-$(echo "$NAME" | tr 'A-Z_' 'a-z-')"
  gcloud secrets describe "$SID" $P >/dev/null 2>&1 || gcloud secrets create "$SID" --replication-policy=automatic $P
  CUR=$(gcloud secrets versions access latest --secret="$SID" $P 2>/dev/null || true)
  [ "$CUR" = "$VAL" ] || printf %s "$VAL" | gcloud secrets versions add "$SID" --data-file=- $P >/dev/null
  gcloud secrets add-iam-policy-binding "$SID" --member="serviceAccount:$SA" \
    --role=roles/secretmanager.secretAccessor $P >/dev/null
  SECRETS="$SECRETS${SECRETS:+,}$NAME=$SID:latest"
  echo "  $NAME -> $SID"
done

echo "== Deploy $SERVICE_NAME ($GCP_REGION)"
# ^|^ makes | the separator so values may contain commas
# the image is built from the committed code, with deploy/Dockerfile at the root of what is uploaded
STAGE=$(mktemp -d "${TMPDIR:-/tmp}/meetings-deploy.XXXXXX")   # left for the system to clean up
git archive HEAD | tar -x -C "$STAGE"
cp deploy/Dockerfile "$STAGE/Dockerfile"; cp deploy/Dockerfile.dockerignore "$STAGE/.dockerignore"
gcloud run deploy "$SERVICE_NAME" --source "$STAGE" --region="$GCP_REGION" $P \
  --service-account="$SA" --no-allow-unauthenticated --iap \
  --execution-environment=gen2 --max-instances=1 --no-cpu-throttling --memory=1Gi --timeout=3600 \
  --add-volume="name=notes,type=cloud-storage,bucket=$GCS_BUCKET,mount-options=uid=1000;gid=1000" \
  --add-volume-mount=volume=notes,mount-path=/data \
  --set-env-vars="^|^MEETINGS_ME=$MEETINGS_ME|TZ=$TZ|MEETINGS_LLM_ORDER=$MEETINGS_LLM_ORDER|MEETINGS_REFRESH_STEPS=$MEETINGS_REFRESH_STEPS|MEETING_ALLOWED_HOSTS=$MEETING_ALLOWED_HOSTS" \
  ${SECRETS:+--set-secrets="$SECRETS"}

echo "== IAP access for $ACCESS_EMAIL"
gcloud iap web add-iam-policy-binding --resource-type=cloud-run --service="$SERVICE_NAME" --region="$GCP_REGION" \
  --member="user:$ACCESS_EMAIL" --role=roles/iap.httpsResourceAccessor $P >/dev/null

URL=$(gcloud run services describe "$SERVICE_NAME" --region="$GCP_REGION" $P --format='value(status.url)')
echo "Done: $URL  (sign in as $ACCESS_EMAIL)"
echo "Push your notes with: deploy/cloudrun/sync.sh"
