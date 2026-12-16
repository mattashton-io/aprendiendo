#!/usr/bin/env bash
set -euo pipefail

# Deploy Aprendiendo Spanish Coaching Studio (`aprendiendo-web`) to Cloud Run (us-east4)
# behind native GCP Identity-Aware Proxy (IAP).
#
# Usage:
#   ./deploy_web.sh

PROJECT_ID="${GCP_PROJECT_ID:-aprendiendo-517200}"
REGION="${GCP_REGION:-us-east4}"
SERVICE_NAME="${CLOUD_RUN_SERVICE:-aprendiendo-web}"
BUCKET_NAME="${GCS_LESSONS_BUCKET:-aprendiendo-517200-lessons}"
SA_NAME="aprendiendo-web"
SA_EMAIL="${SA_NAME}@${PROJECT_ID}.iam.gserviceaccount.com"
IAP_USER="${IAP_USER:-matt@ashtonlabs.cloud}"

echo "==> 1. Ensuring required APIs are enabled on ${PROJECT_ID}..."
gcloud services enable \
  run.googleapis.com \
  cloudbuild.googleapis.com \
  artifactregistry.googleapis.com \
  iap.googleapis.com \
  cloudresourcemanager.googleapis.com \
  secretmanager.googleapis.com \
  --project="${PROJECT_ID}" --quiet

echo "==> 2. Creating service account ${SA_EMAIL} (if needed)..."
gcloud iam service-accounts create "${SA_NAME}" \
  --display-name="Aprendiendo Web Tutor App" \
  --project="${PROJECT_ID}" --quiet || true

echo "==> 3. Granting Storage Object Admin & Service Usage Consumer..."
gcloud storage buckets add-iam-policy-binding "gs://${BUCKET_NAME}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/storage.objectAdmin" \
  --project="${PROJECT_ID}" --quiet >/dev/null
gcloud projects add-iam-policy-binding "${PROJECT_ID}" \
  --member="serviceAccount:${SA_EMAIL}" \
  --role="roles/serviceusage.serviceUsageConsumer" \
  --condition=None \
  --quiet >/dev/null

echo "==> 4. Granting Secret Manager access to gemini-api-key and maps-api-key..."
for SECRET_NAME in gemini-api-key maps-api-key; do
  gcloud secrets add-iam-policy-binding "${SECRET_NAME}" \
    --member="serviceAccount:${SA_EMAIL}" \
    --role="roles/secretmanager.secretAccessor" \
    --project="${PROJECT_ID}" --quiet >/dev/null
done

echo "==> 5. Ensuring Artifact Registry repository exists in ${REGION}..."
AR_REPO="aprendiendo"
IMAGE_URI="${REGION}-docker.pkg.dev/${PROJECT_ID}/${AR_REPO}/${SERVICE_NAME}:latest"
gcloud artifacts repositories create "${AR_REPO}" \
  --repository-format=docker \
  --location="${REGION}" \
  --description="Aprendiendo container images" \
  --project="${PROJECT_ID}" --quiet 2>/dev/null || true

echo "==> 6. Building container image via Cloud Build..."
REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
gcloud builds submit "${REPO_ROOT}" \
  --config="${REPO_ROOT}/cloudbuild_web.yaml" \
  --substitutions="_IMAGE_URI=${IMAGE_URI}" \
  --project="${PROJECT_ID}" --quiet

echo "==> 7. Deploying ${SERVICE_NAME} to Cloud Run (${REGION}) behind Global LB + IAP..."
gcloud beta run deploy "${SERVICE_NAME}" \
  --image="${IMAGE_URI}" \
  --region="${REGION}" \
  --platform=managed \
  --service-account="${SA_EMAIL}" \
  --memory=1Gi \
  --timeout=180 \
  --ingress=internal-and-cloud-load-balancing \
  --no-iap \
  --set-env-vars="GCP_PROJECT_ID=${PROJECT_ID},GCS_LESSONS_BUCKET=${BUCKET_NAME}" \
  --set-secrets="GEMINI_API_KEY=gemini-api-key:latest,MAPS_API_KEY=maps-api-key:latest" \
  --project="${PROJECT_ID}" --quiet

echo "==> 8. Ensuring IAP Service Agent can invoke Cloud Run & LB Backend IAP access for ${IAP_USER}..."
PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)' --quiet)"
gcloud run services add-iam-policy-binding "${SERVICE_NAME}" \
  --region="${REGION}" \
  --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-iap.iam.gserviceaccount.com" \
  --role="roles/run.invoker" \
  --project="${PROJECT_ID}" --quiet >/dev/null

gcloud iap web add-iam-policy-binding \
  --resource-type=backend-services \
  --service="aprendiendo-web-backend" \
  --member="user:${IAP_USER}" \
  --role="roles/iap.httpsResourceAccessor" \
  --project="${PROJECT_ID}" --quiet || true

SERVICE_URL="$(gcloud run services describe "${SERVICE_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --format='value(status.url)')"

echo ""
echo "======================================================================"
echo "Aprendiendo Spanish Coaching Studio deployed with IAP!"
echo "URL:  ${SERVICE_URL}"
echo "User: ${IAP_USER}"
echo "======================================================================"
