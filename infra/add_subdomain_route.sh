#!/usr/bin/env bash
set -euo pipefail

# Attach any future Cloud Run service in aprendiendo-517200 to the shared
# Global External Application Load Balancer and wildcard *.apps.ashtonlabs.cloud cert.
#
# Usage:
#   ./infra/add_subdomain_route.sh <subdomain> <cloud-run-service> [region] [enable-iap:true|false]
# Example:
#   ./infra/add_subdomain_route.sh golf golf-app us-east4 true

SUBDOMAIN="${1:?Usage: $0 <subdomain> <cloud-run-service> [region] [enable-iap]}"
SERVICE="${2:?Usage: $0 <subdomain> <cloud-run-service> [region] [enable-iap]}"
REGION="${3:-us-east4}"
ENABLE_IAP="${4:-true}"

PROJECT_ID="${GCP_PROJECT_ID:-aprendiendo-517200}"
DOMAIN="apps.ashtonlabs.cloud"
FQDN="${SUBDOMAIN}.${DOMAIN}"
IAP_USER="${IAP_USER:-matt@ashtonlabs.cloud}"
URL_MAP_NAME="ashtonlabs-apps-url-map"
NEG_NAME="${SERVICE}-neg"
BACKEND_NAME="${SERVICE}-backend"

echo "==> Adding https://${FQDN} -> Cloud Run service ${SERVICE} (${REGION})..."

gcloud compute network-endpoint-groups create "${NEG_NAME}" \
  --region="${REGION}" \
  --network-endpoint-type=serverless \
  --cloud-run-service="${SERVICE}" \
  --project="${PROJECT_ID}" --quiet 2>/dev/null || true

gcloud compute backend-services create "${BACKEND_NAME}" \
  --load-balancing-scheme=EXTERNAL_MANAGED \
  --global \
  --project="${PROJECT_ID}" --quiet 2>/dev/null || true

gcloud compute backend-services add-backend "${BACKEND_NAME}" \
  --global \
  --network-endpoint-group="${NEG_NAME}" \
  --network-endpoint-group-region="${REGION}" \
  --project="${PROJECT_ID}" --quiet 2>/dev/null || true

if [[ "${ENABLE_IAP}" == "true" ]]; then
  PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)' --quiet)"
  gcloud run services add-iam-policy-binding "${SERVICE}" \
    --region="${REGION}" \
    --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-iap.iam.gserviceaccount.com" \
    --role="roles/run.invoker" \
    --project="${PROJECT_ID}" --quiet >/dev/null || true
  gcloud compute backend-services update "${BACKEND_NAME}" \
    --global --iap=enabled --project="${PROJECT_ID}" --quiet || true
  gcloud iap web add-iam-policy-binding \
    --resource-type=backend-services \
    --service="${BACKEND_NAME}" \
    --member="user:${IAP_USER}" \
    --role="roles/iap.httpsResourceAccessor" \
    --project="${PROJECT_ID}" --quiet || true
fi

gcloud compute url-maps add-path-matcher "${URL_MAP_NAME}" \
  --path-matcher-name="${SUBDOMAIN}-matcher" \
  --default-service="${BACKEND_NAME}" \
  --new-hosts="${FQDN}" \
  --global \
  --project="${PROJECT_ID}" --quiet

echo "Done! https://${FQDN} is routed (covered automatically by *.${DOMAIN} DNS & wildcard SSL)."
