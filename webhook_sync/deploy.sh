#!/usr/bin/env bash
set -euo pipefail

# Deploy Aprendiendo Drive-to-GCS & SKILLS.md Auto-Sync Webhook to Cloud Run.
# Reads `gemini-api-key` and `drive-folder-id` directly from GCP Secret Manager.
# Usage:
#   ./webhook_sync/deploy.sh

PROJECT_ID="${GCP_PROJECT_ID:-aprendiendo-517200}"
REGION="${GCP_REGION:-us-west1}"
SERVICE_NAME="${CLOUD_RUN_SERVICE:-aprendiendo-drive-sync}"
BUCKET_NAME="${GCS_LESSONS_BUCKET:-aprendiendo-517200-lessons}"
SA_NAME="aprendiendo-drive-sync"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
WEBHOOK_TOKEN="${DRIVE_WEBHOOK_TOKEN:-$(openssl rand -hex 16)}"

echo "==> 1. Enabling required APIs on ${PROJECT_ID}..."
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  drive.googleapis.com \
  cloudscheduler.googleapis.com \
  secretmanager.googleapis.com \
  --project="${PROJECT_ID}" --quiet

echo "==> 2. Creating service account ${SA_EMAIL} (if needed)..."
gcloud iam service-accounts create "${SA_NAME}" \
  --display-name="Aprendiendo Drive-to-GCS Sync" \
  --project="${PROJECT_ID}" --quiet || true

echo "==> 3. Granting Storage Object Admin & Service Usage Consumer..."
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET_NAME}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/storage.objectAdmin" \
  --project="${PROJECT_ID}" --quiet
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/serviceusage.serviceUsageConsumer" \
  --condition=None \
  --quiet >/dev/null

echo "==> 4. Granting Secret Manager access to gemini-api-key and drive-folder-id..."
for SECRET_NAME in gemini-api-key drive-folder-id; do
  gcloud secrets add-iam-policy-binding "${SECRET_NAME}" \
    --member="serviceAccount:${SA_EMAIL}" \
    --role="roles/secretmanager.secretAccessor" \
    --project="${PROJECT_ID}" --quiet
done

echo "==> 5. Ensuring Artifact Registry repository & Cloud Build SA permissions..."
AR_REPO="aprendiendo"
IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${SERVICE_NAME}:latest"
gcloud artifacts repositories create "${AR_REPO}" \
  --repository-format=docker \
  --location="${REGION}" \
  --description="Aprendiendo container images" \
  --project="${PROJECT_ID}" --quiet 2>/dev/null || true

PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)' --quiet)"
COMPUTE_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
for BUILD_ROLE in roles/cloudbuild.builds.builder roles/storage.objectViewer roles/artifactregistry.writer roles/logging.logWriter; do
  gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
    --member="serviceAccount:${COMPUTE_SA}" \
    --role="${BUILD_ROLE}" \
    --condition=None \
    --quiet >/dev/null
done

echo "==> 6. Building & deploying Cloud Run service ${SERVICE_NAME}..."
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
gcloud builds submit "${REPO_ROOT}" \
  --config="${REPO_ROOT}/webhook_sync/cloudbuild.yaml" \
  --substitutions="_IMAGE_URI=${IMAGE_URI}" \
  --ignore-file="${REPO_ROOT}/webhook_sync/.gcloudignore" \
  --project="${PROJECT_ID}" --quiet

gcloud run deploy "${SERVICE_NAME}" \
  --image="${IMAGE_URI}" \
  --region="${REGION}" \
  --platform=managed \
  --service-account="${SA_EMAIL}" \
  --memory=2Gi \
  --timeout=600 \
  --allow-unauthenticated \
  --set-env-vars="GCP_PROJECT_ID=${PROJECT_ID},GCS_LESSONS_BUCKET=${BUCKET_NAME},DRIVE_WEBHOOK_TOKEN=${WEBHOOK_TOKEN}" \
  --set-secrets="GEMINI_API_KEY=gemini-api-key:latest,DRIVE_FOLDER_ID=drive-folder-id:latest" \
  --project="${PROJECT_ID}" --quiet

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --format='value(status.url)')"

echo ""
echo "======================================================================"
echo "Deployed: ${SERVICE_URL}"
echo ""
echo "NEXT STEPS:"
echo "1. Share your Google Drive folder (Viewer) with:"
echo "   ${SA_EMAIL}"
echo "2. Register the Drive push-notification webhook:"
echo "   curl -X POST '${SERVICE_URL}/watch/register' -H 'Content-Type: application/json' \\"
echo "     -d '{\"webhook_url\": \"${SERVICE_URL}\"}'"
echo "3. (Optional) Add a Cloud Scheduler job to poll /sync/drive every 30 min:"
echo "   gcloud scheduler jobs create http aprendiendo-drive-sync-poll \\"
echo "     --location=${REGION} --schedule='*/30 * * * *' --uri='${SERVICE_URL}/sync/drive' \\"
echo "     --http-method=POST --project=${PROJECT_ID}"
echo "======================================================================"
