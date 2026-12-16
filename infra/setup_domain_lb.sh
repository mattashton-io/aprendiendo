#!/usr/bin/env bash
set -euo pipefail

# Provision GCP Cloud DNS (apps.ashtonlabs.cloud), Wildcard Google-Managed SSL
# (*.apps.ashtonlabs.cloud via Certificate Manager), and a Shared Global External
# Application Load Balancer with IAP in project aprendiendo-517200.
#
# Usage:
#   ./infra/setup_domain_lb.sh

PROJECT_ID="${GCP_PROJECT_ID:-aprendiendo-517200}"
REGION="${GCP_REGION:-us-east4}"
ZONE_NAME="apps-ashtonlabs-cloud"
DOMAIN="apps.ashtonlabs.cloud"
APP_SUBDOMAIN="aprendiendo.${DOMAIN}"
CLOUD_RUN_SERVICE="aprendiendo-web"
IAP_USER="${IAP_USER:-matt@ashtonlabs.cloud}"

IP_NAME="ashtonlabs-apps-ip"
DNS_AUTH_NAME="apps-ashtonlabs-dns-auth"
CERT_NAME="ashtonlabs-apps-wildcard-cert"
CERT_MAP_NAME="ashtonlabs-apps-cert-map"
NEG_NAME="aprendiendo-web-neg"
BACKEND_NAME="aprendiendo-web-backend"
URL_MAP_NAME="ashtonlabs-apps-url-map"
HTTPS_PROXY_NAME="ashtonlabs-apps-https-proxy"
HTTPS_RULE_NAME="ashtonlabs-apps-https-rule"
HTTP_REDIRECT_MAP="ashtonlabs-apps-http-redirect"
HTTP_PROXY_NAME="ashtonlabs-apps-http-proxy"
HTTP_RULE_NAME="ashtonlabs-apps-http-rule"

echo "==> 1. Enabling Cloud DNS, Compute Engine, Certificate Manager, and IAP APIs..."
gcloud services enable \
  dns.googleapis.com \
  compute.googleapis.com \
  certificatemanager.googleapis.com \
  iap.googleapis.com \
  --project="${PROJECT_ID}" --quiet

echo "==> 2. Creating Cloud DNS public zone ${ZONE_NAME} (${DOMAIN}.)..."
if ! gcloud dns managed-zones describe "${ZONE_NAME}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  gcloud dns managed-zones create "${ZONE_NAME}" \
    --dns-name="${DOMAIN}." \
    --description="Delegated subdomain zone for Ashton Labs apps" \
    --visibility=public \
    --project="${PROJECT_ID}" --quiet
fi

echo "==> 3. Reserving global static IPv4 address ${IP_NAME}..."
if ! gcloud compute addresses describe "${IP_NAME}" --global --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  gcloud compute addresses create "${IP_NAME}" \
    --network-tier=PREMIUM \
    --ip-version=IPV4 \
    --global \
    --project="${PROJECT_ID}" --quiet
fi
LB_IP="$(gcloud compute addresses describe "${IP_NAME}" --global --project="${PROJECT_ID}" --format='value(address)' --quiet)"
echo "    Global LB IP: ${LB_IP}"

echo "==> 4. Creating Cloud DNS A records for ${DOMAIN} and *.${DOMAIN}..."
for REC_NAME in "${DOMAIN}." "*.${DOMAIN}."; do
  gcloud dns record-sets create "${REC_NAME}" \
    --zone="${ZONE_NAME}" \
    --type=A \
    --ttl=300 \
    --rrdatas="${LB_IP}" \
    --project="${PROJECT_ID}" --quiet 2>/dev/null || \
  gcloud dns record-sets update "${REC_NAME}" \
    --zone="${ZONE_NAME}" \
    --type=A \
    --ttl=300 \
    --rrdatas="${LB_IP}" \
    --project="${PROJECT_ID}" --quiet
done

echo "==> 5. Creating Certificate Manager DNS Authorization & Wildcard SSL cert..."
if ! gcloud certificate-manager dns-authorizations describe "${DNS_AUTH_NAME}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  gcloud certificate-manager dns-authorizations create "${DNS_AUTH_NAME}" \
    --domain="${DOMAIN}" \
    --project="${PROJECT_ID}" --quiet
fi

ACME_NAME="$(gcloud certificate-manager dns-authorizations describe "${DNS_AUTH_NAME}" --project="${PROJECT_ID}" --format='value(dnsResourceRecord.name)' --quiet)"
ACME_DATA="$(gcloud certificate-manager dns-authorizations describe "${DNS_AUTH_NAME}" --project="${PROJECT_ID}" --format='value(dnsResourceRecord.data)' --quiet)"

gcloud dns record-sets create "${ACME_NAME}" \
  --zone="${ZONE_NAME}" \
  --type=CNAME \
  --ttl=300 \
  --rrdatas="${ACME_DATA}" \
  --project="${PROJECT_ID}" --quiet 2>/dev/null || \
gcloud dns record-sets update "${ACME_NAME}" \
  --zone="${ZONE_NAME}" \
  --type=CNAME \
  --ttl=300 \
  --rrdatas="${ACME_DATA}" \
  --project="${PROJECT_ID}" --quiet

if ! gcloud certificate-manager certificates describe "${CERT_NAME}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  gcloud certificate-manager certificates create "${CERT_NAME}" \
    --domains="${DOMAIN},*.${DOMAIN}" \
    --dns-authorizations="${DNS_AUTH_NAME}" \
    --project="${PROJECT_ID}" --quiet
fi

if ! gcloud certificate-manager maps describe "${CERT_MAP_NAME}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  gcloud certificate-manager maps create "${CERT_MAP_NAME}" --project="${PROJECT_ID}" --quiet
fi

gcloud certificate-manager maps entries create "apps-root-entry" \
  --map="${CERT_MAP_NAME}" \
  --certificates="${CERT_NAME}" \
  --hostname="${DOMAIN}" \
  --project="${PROJECT_ID}" --quiet 2>/dev/null || true

gcloud certificate-manager maps entries create "apps-wildcard-entry" \
  --map="${CERT_MAP_NAME}" \
  --certificates="${CERT_NAME}" \
  --hostname="*.${DOMAIN}" \
  --project="${PROJECT_ID}" --quiet 2>/dev/null || true

echo "==> 6. Creating Serverless NEG & Backend Service (IAP enabled) for ${CLOUD_RUN_SERVICE}..."
if ! gcloud compute network-endpoint-groups describe "${NEG_NAME}" --region="${REGION}" --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  gcloud compute network-endpoint-groups create "${NEG_NAME}" \
    --region="${REGION}" \
    --network-endpoint-type=serverless \
    --cloud-run-service="${CLOUD_RUN_SERVICE}" \
    --project="${PROJECT_ID}" --quiet
fi

if ! gcloud compute backend-services describe "${BACKEND_NAME}" --global --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  gcloud compute backend-services create "${BACKEND_NAME}" \
    --load-balancing-scheme=EXTERNAL_MANAGED \
    --global \
    --project="${PROJECT_ID}" --quiet
fi

gcloud compute backend-services add-backend "${BACKEND_NAME}" \
  --global \
  --network-endpoint-group="${NEG_NAME}" \
  --network-endpoint-group-region="${REGION}" \
  --project="${PROJECT_ID}" --quiet 2>/dev/null || true

echo "==> 7. Enabling IAP on ${BACKEND_NAME} and granting access to ${IAP_USER}..."
PROJECT_NUMBER="$(gcloud projects describe "${PROJECT_ID}" --format='value(projectNumber)' --quiet)"
gcloud beta services identity create --service=iap.googleapis.com --project="${PROJECT_ID}" --quiet >/dev/null 2>&1 || true
gcloud run services add-iam-policy-binding "${CLOUD_RUN_SERVICE}" \
  --region="${REGION}" \
  --member="serviceAccount:service-${PROJECT_NUMBER}@gcp-sa-iap.iam.gserviceaccount.com" \
  --role="roles/run.invoker" \
  --project="${PROJECT_ID}" --quiet >/dev/null

gcloud compute backend-services update "${BACKEND_NAME}" \
  --global \
  --iap=enabled \
  --project="${PROJECT_ID}" --quiet || true

gcloud iap web add-iam-policy-binding \
  --resource-type=backend-services \
  --service="${BACKEND_NAME}" \
  --member="user:${IAP_USER}" \
  --role="roles/iap.httpsResourceAccessor" \
  --project="${PROJECT_ID}" --quiet || true

echo "==> 8. Creating URL Map, Target HTTPS Proxy, and Global Forwarding Rules..."
if ! gcloud compute url-maps describe "${URL_MAP_NAME}" --global --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  gcloud compute url-maps create "${URL_MAP_NAME}" \
    --default-service="${BACKEND_NAME}" \
    --global \
    --project="${PROJECT_ID}" --quiet
fi

gcloud compute url-maps add-path-matcher "${URL_MAP_NAME}" \
  --path-matcher-name="aprendiendo-matcher" \
  --default-service="${BACKEND_NAME}" \
  --new-hosts="${APP_SUBDOMAIN}" \
  --global \
  --project="${PROJECT_ID}" --quiet 2>/dev/null || true

if ! gcloud compute target-https-proxies describe "${HTTPS_PROXY_NAME}" --global --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  gcloud compute target-https-proxies create "${HTTPS_PROXY_NAME}" \
    --url-map="${URL_MAP_NAME}" \
    --certificate-map="${CERT_MAP_NAME}" \
    --global \
    --project="${PROJECT_ID}" --quiet
fi

if ! gcloud compute forwarding-rules describe "${HTTPS_RULE_NAME}" --global --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  gcloud compute forwarding-rules create "${HTTPS_RULE_NAME}" \
    --load-balancing-scheme=EXTERNAL_MANAGED \
    --network-tier=PREMIUM \
    --address="${IP_NAME}" \
    --global \
    --target-https-proxy="${HTTPS_PROXY_NAME}" \
    --ports=443 \
    --project="${PROJECT_ID}" --quiet
fi

# HTTP -> HTTPS redirect
if ! gcloud compute url-maps describe "${HTTP_REDIRECT_MAP}" --global --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  gcloud compute url-maps import "${HTTP_REDIRECT_MAP}" --global --project="${PROJECT_ID}" --quiet <<EOF
name: ${HTTP_REDIRECT_MAP}
defaultUrlRedirect:
  httpsRedirect: true
  redirectResponseCode: MOVED_PERMANENTLY_DEFAULT
EOF
fi

if ! gcloud compute target-http-proxies describe "${HTTP_PROXY_NAME}" --global --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  gcloud compute target-http-proxies create "${HTTP_PROXY_NAME}" \
    --url-map="${HTTP_REDIRECT_MAP}" \
    --global \
    --project="${PROJECT_ID}" --quiet
fi

if ! gcloud compute forwarding-rules describe "${HTTP_RULE_NAME}" --global --project="${PROJECT_ID}" --quiet >/dev/null 2>&1; then
  gcloud compute forwarding-rules create "${HTTP_RULE_NAME}" \
    --load-balancing-scheme=EXTERNAL_MANAGED \
    --network-tier=PREMIUM \
    --address="${IP_NAME}" \
    --global \
    --target-http-proxy="${HTTP_PROXY_NAME}" \
    --ports=80 \
    --project="${PROJECT_ID}" --quiet
fi

NS_RECORDS="$(gcloud dns managed-zones describe "${ZONE_NAME}" --project="${PROJECT_ID}" --format='value(nameServers)' --quiet)"

echo ""
echo "======================================================================"
echo "Provisioned Shared Global LB + Cloud DNS for ${DOMAIN}!"
echo "Global Static IP: ${LB_IP}"
echo "Target URL:       https://${APP_SUBDOMAIN}"
echo ""
echo "ACTION REQUIRED AT YOUR REGISTRAR (Squarespace / Google Domains):"
echo "Add 4 NS records for host 'apps' (apps.ashtonlabs.cloud) pointing to:"
echo "${NS_RECORDS}" | tr ';' '\n' | sed 's/^/  - /'
echo ""
echo "Once NS records propagate (~5-15 min) and the wildcard SSL cert is ACTIVE,"
echo "lock down direct *.run.app access with:"
echo "  gcloud beta run services update ${CLOUD_RUN_SERVICE} \\"
echo "    --region=${REGION} --ingress=internal-and-cloud-load-balancing \\"
echo "    --no-iap --project=${PROJECT_ID}"
echo "======================================================================"
