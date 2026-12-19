#!/usr/bin/env bash
# Build and deploy Meetings Cloud (multi-tenant SaaS) to Google Cloud Run.
# Reads deploy/saas.env (copy deploy/saas.env.example). Safe to re-run.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$ROOT"

if [ ! -f deploy/saas.env ]; then
  echo "Copy deploy/saas.env.example to deploy/saas.env and fill it in first."
  exit 1
fi

set -a
# shellcheck disable=SC1091
source deploy/saas.env
set +a

P="--project=${GCP_PROJECT}"
SA="meetings-saas-run@${GCP_PROJECT}.iam.gserviceaccount.com"

echo "== Enabling required GCP APIs"
gcloud services enable run.googleapis.com cloudbuild.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com "$P"

echo "== Ensuring service account ${SA}"
gcloud iam service-accounts describe "$SA" "$P" >/dev/null 2>&1 || \
  gcloud iam service-accounts create meetings-saas-run --display-name="Meetings SaaS Cloud Run" "$P"

echo "== Syncing secrets to Secret Manager"
SECRETS=""
for NAME in DATABASE_URL SESSION_SECRET SAAS_ENCRYPTION_KEY GOOGLE_CLIENT_ID GOOGLE_CLIENT_SECRET \
            PLATFORM_CLAUDE_OAUTH_TOKEN PLATFORM_ANTHROPIC_API_KEY PLATFORM_OPENAI_API_KEY \
            PLATFORM_OPENROUTER_API_KEY PLATFORM_GEMINI_API_KEY; do
  VAL="${!NAME:-}"
  [ -n "$VAL" ] || continue
  SID="meetings-saas-$(echo "$NAME" | tr 'A-Z_' 'a-z-')"
  gcloud secrets describe "$SID" "$P" >/dev/null 2>&1 || \
    gcloud secrets create "$SID" --replication-policy=automatic "$P"
  CUR="$(gcloud secrets versions access latest --secret="$SID" "$P" 2>/dev/null || true)"
  if [ "$CUR" != "$VAL" ]; then
    printf %s "$VAL" | gcloud secrets versions add "$SID" --data-file=- "$P" >/dev/null
  fi
  gcloud secrets add-iam-policy-binding "$SID" \
    --member="serviceAccount:${SA}" \
    --role="roles/secretmanager.secretAccessor" "$P" >/dev/null
  SECRETS="${SECRETS}${SECRETS:+,}${NAME}=${SID}:latest"
  echo "  ${NAME} -> ${SID}"
done

echo "== Deploying ${SERVICE_NAME} to Cloud Run (${GCP_REGION})"
gcloud run deploy "$SERVICE_NAME" \
  --source "$ROOT" \
  --region="$GCP_REGION" \
  "$P" \
  --service-account="$SA" \
  --allow-unauthenticated \
  --execution-environment=gen2 \
  --memory=1Gi \
  --cpu=1 \
  --min-instances=0 \
  --max-instances=5 \
  --timeout=300 \
  --set-env-vars="APP_BASE_URL=${APP_BASE_URL},COOKIE_SECURE=true,ALLOW_DEV_LOGIN=${ALLOW_DEV_LOGIN:-false},GOOGLE_INCLUDE_WORKSPACE_CHAT=${GOOGLE_INCLUDE_WORKSPACE_CHAT:-0},GOOGLE_ALLOW_GMAIL_DRAFTS=${GOOGLE_ALLOW_GMAIL_DRAFTS:-0}" \
  ${SECRETS:+--set-secrets="$SECRETS"}

URL="$(gcloud run services describe "$SERVICE_NAME" --region="$GCP_REGION" "$P" --format='value(status.url)')"
echo ""
echo "Deployed: ${URL}"
echo "Make sure ${URL}/auth/google/callback is added to your Google OAuth Authorized Redirect URIs!"
