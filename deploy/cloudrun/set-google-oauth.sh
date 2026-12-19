#!/usr/bin/env bash
# Store Google OAuth Client ID & Secret (and optional platform Claude token) in GCP Secret Manager
# and bind them to Cloud Run service `meetings-saas` in europe-west3.
#
# Usage:
#   ./deploy/cloudrun/set-google-oauth.sh "<GOOGLE_CLIENT_ID>" "<GOOGLE_CLIENT_SECRET>" [PLATFORM_CLAUDE_OAUTH_TOKEN]
set -euo pipefail

if [ $# -lt 2 ]; then
  echo "Usage: $0 <GOOGLE_CLIENT_ID> <GOOGLE_CLIENT_SECRET> [PLATFORM_CLAUDE_OAUTH_TOKEN]"
  exit 1
fi

PROJECT="${GCP_PROJECT:-meetings-518214}"
REGION="${GCP_REGION:-europe-west3}"
SERVICE="${SERVICE_NAME:-meetings-saas}"
RUN_SA="meetings-saas-run@${PROJECT}.iam.gserviceaccount.com"

CLIENT_ID="$1"
CLIENT_SECRET="$2"
CLAUDE_TOKEN="${3:-}"

upsert_secret() {
  local sid="$1"
  local val="$2"
  gcloud secrets describe "$sid" --project="$PROJECT" >/dev/null 2>&1 || \
    gcloud secrets create "$sid" --replication-policy=automatic --project="$PROJECT" >/dev/null
  printf %s "$val" | gcloud secrets versions add "$sid" --data-file=- --project="$PROJECT" >/dev/null
  gcloud secrets add-iam-policy-binding "$sid" \
    --member="serviceAccount:${RUN_SA}" \
    --role="roles/secretmanager.secretAccessor" \
    --project="$PROJECT" --quiet >/dev/null
  echo "  Updated secret: $sid"
}

echo "== Storing secrets in Secret Manager ($PROJECT) =="
upsert_secret "meetings-saas-google-client-id" "$CLIENT_ID"
upsert_secret "meetings-saas-google-client-secret" "$CLIENT_SECRET"

SECRETS="GOOGLE_CLIENT_ID=meetings-saas-google-client-id:latest,GOOGLE_CLIENT_SECRET=meetings-saas-google-client-secret:latest"
if [ -n "$CLAUDE_TOKEN" ]; then
  upsert_secret "meetings-saas-platform-claude-token" "$CLAUDE_TOKEN"
  SECRETS="${SECRETS},PLATFORM_CLAUDE_OAUTH_TOKEN=meetings-saas-platform-claude-token:latest"
fi

URL="$(gcloud run services describe "$SERVICE" --project="$PROJECT" --region="$REGION" --format='value(status.url)')"
echo "== Updating Cloud Run service $SERVICE ($REGION) with APP_BASE_URL=$URL =="
gcloud run services update "$SERVICE" \
  --project="$PROJECT" \
  --region="$REGION" \
  --update-env-vars="APP_BASE_URL=${URL},COOKIE_SECURE=true" \
  --update-secrets="$SECRETS"

echo ""
echo "Done! Google OAuth is now live on: ${URL}"
echo "Redirect URI: ${URL}/auth/google/callback"
