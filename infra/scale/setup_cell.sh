#!/usr/bin/env bash
# Provisions ONE cell of the planet-scale deployment. Run once per cell (cell-0, cell-1, ...).
# A cell = Spanner instance + Vector Search index + buckets + ingestion worker + API in several regions
# behind one global HTTPS load balancer with Cloud Armor rate limits. Cells share nothing.
set -euo pipefail

PROJECT_ID="${PROJECT_ID:?set PROJECT_ID}"
CELL_ID="${CELL_ID:-cell-0}"
HOME_REGION="${HOME_REGION:-us-central1}"                      # Spanner, Vector Search, worker
API_REGIONS="${API_REGIONS:-us-central1 us-east1 europe-west1 asia-south1}"
DOMAIN="${DOMAIN:?set DOMAIN, e.g. ${CELL_ID}.api.example.com}"
SPANNER_MIN_PU="${SPANNER_MIN_PU:-1000}"
SPANNER_MAX_PU="${SPANNER_MAX_PU:-100000}"
RATE_PER_MIN="${RATE_PER_MIN:-600}"                            # requests per minute per caller
JWT_AUDIENCE="${JWT_AUDIENCE:?set JWT_AUDIENCE (your Identity Platform project id)}"
P="excelrag-${CELL_ID}"
RAW="${PROJECT_ID}-${P}-raw"; ASSETS="${PROJECT_ID}-${P}-assets"
IMAGE="${HOME_REGION}-docker.pkg.dev/${PROJECT_ID}/excelrag/excelrag:latest"
SA_API="excelrag-api@${PROJECT_ID}.iam.gserviceaccount.com"
SA_WORKER="excelrag-worker@${PROJECT_ID}.iam.gserviceaccount.com"
HERE="$(cd "$(dirname "$0")" && pwd)"

gcloud config set project "$PROJECT_ID"
gcloud services enable spanner.googleapis.com aiplatform.googleapis.com compute.googleapis.com run.googleapis.com

echo "== 1. Spanner (managed autoscaling) + schema"
gcloud spanner instances create "$P" --config="regional-${HOME_REGION}" --description="excelrag ${CELL_ID}" \
  --autoscaling-min-processing-units="$SPANNER_MIN_PU" --autoscaling-max-processing-units="$SPANNER_MAX_PU" \
  --autoscaling-high-priority-cpu-target=65 --autoscaling-storage-target=90 2>/dev/null || true
gcloud spanner databases create excelrag --instance="$P" 2>/dev/null || true
gcloud spanner instances add-iam-policy-binding "$P" --member="serviceAccount:${SA_WORKER}" --role=roles/spanner.databaseUser -q >/dev/null
gcloud spanner instances add-iam-policy-binding "$P" --member="serviceAccount:${SA_API}" --role=roles/spanner.databaseUser -q >/dev/null
PYTHONPATH=src EXCELRAG_BACKEND=scale GOOGLE_CLOUD_PROJECT="$PROJECT_ID" SPANNER_INSTANCE="$P" SPANNER_DATABASE=excelrag \
  python3 -m excelrag.cli bootstrap

echo "== 2. Buckets (old snapshots expire after 7 days; pointers only ever reference the newest)"
for b in "$RAW" "$ASSETS"; do
  gcloud storage buckets create "gs://${b}" --location="$HOME_REGION" --uniform-bucket-level-access 2>/dev/null || true
done
cat > /tmp/lifecycle.json <<'JSON'
{"rule": [{"action": {"type": "Delete"}, "condition": {"age": 7, "matchesPrefix": ["snapshots/"]}}]}
JSON
gcloud storage buckets update "gs://${ASSETS}" --lifecycle-file=/tmp/lifecycle.json
gcloud storage buckets add-iam-policy-binding "gs://${ASSETS}" --member="serviceAccount:${SA_WORKER}" --role=roles/storage.objectAdmin -q >/dev/null
gcloud storage buckets add-iam-policy-binding "gs://${ASSETS}" --member="serviceAccount:${SA_API}" --role=roles/storage.objectViewer -q >/dev/null
gcloud storage buckets add-iam-policy-binding "gs://${RAW}" --member="serviceAccount:${SA_WORKER}" --role=roles/storage.objectViewer -q >/dev/null
gcloud storage buckets add-iam-policy-binding "gs://${RAW}" --member="serviceAccount:${SA_API}" --role=roles/storage.objectCreator -q >/dev/null

echo "== 3. Vector Search: streaming index + autoscaling deployment (takes 20-60 min the first time)"
INDEX="$(gcloud ai indexes list --region="$HOME_REGION" --filter="displayName=${P}" --format='value(name)' | head -1)"
if [ -z "$INDEX" ]; then
  gcloud ai indexes create --region="$HOME_REGION" --display-name="$P" \
    --metadata-file="${HERE}/vector_search_index.json" --index-update-method=STREAM_UPDATE
  INDEX="$(gcloud ai indexes list --region="$HOME_REGION" --filter="displayName=${P}" --format='value(name)' | head -1)"
fi
ENDPOINT="$(gcloud ai index-endpoints list --region="$HOME_REGION" --filter="displayName=${P}" --format='value(name)' | head -1)"
if [ -z "$ENDPOINT" ]; then
  gcloud ai index-endpoints create --region="$HOME_REGION" --display-name="$P" --public-endpoint-enabled
  ENDPOINT="$(gcloud ai index-endpoints list --region="$HOME_REGION" --filter="displayName=${P}" --format='value(name)' | head -1)"
fi
DEPLOYED_ID="excelrag_${CELL_ID//-/_}"
gcloud ai index-endpoints deploy-index "$ENDPOINT" --region="$HOME_REGION" --index="$INDEX" \
  --deployed-index-id="$DEPLOYED_ID" --display-name="$P" --min-replica-count=2 --max-replica-count=50 2>/dev/null || true

ENV="EXCELRAG_BACKEND=scale,CELL_ID=${CELL_ID},GOOGLE_CLOUD_PROJECT=${PROJECT_ID},GOOGLE_CLOUD_LOCATION=global"
ENV+=",SPANNER_INSTANCE=${P},SPANNER_DATABASE=excelrag,RAW_BUCKET=${RAW},ASSET_BUCKET=${ASSETS},SNAPSHOT_BUCKET=${ASSETS}"
ENV+=",VECTOR_SEARCH_LOCATION=${HOME_REGION},VECTOR_SEARCH_INDEX=${INDEX},VECTOR_SEARCH_ENDPOINT=${ENDPOINT}"
ENV+=",VECTOR_SEARCH_DEPLOYED_INDEX_ID=${DEPLOYED_ID},LLM_MODEL=${LLM_MODEL:-gemini-4-hydrogen}"

echo "== 4. Ingestion worker (home region) + GCS -> Pub/Sub -> worker with DLQ"
gcloud run deploy "${P}-worker" --image="$IMAGE" --region="$HOME_REGION" --service-account="$SA_WORKER" \
  --no-allow-unauthenticated --set-env-vars="SERVICE=worker,${ENV}" \
  --cpu=2 --memory=4Gi --concurrency=4 --timeout=900 --max-instances=1000
gcloud pubsub topics create "${P}-uploads" 2>/dev/null || true
gcloud pubsub topics create "${P}-uploads-dlq" 2>/dev/null || true
gcloud storage buckets notifications create "gs://${RAW}" --topic="${P}-uploads" --event-types=OBJECT_FINALIZE \
  --object-prefix=tenants/ --payload-format=json 2>/dev/null || true
WORKER_URL="$(gcloud run services describe "${P}-worker" --region="$HOME_REGION" --format='value(status.url)')"
gcloud run services add-iam-policy-binding "${P}-worker" --region="$HOME_REGION" \
  --member="serviceAccount:excelrag-push@${PROJECT_ID}.iam.gserviceaccount.com" --role=roles/run.invoker -q >/dev/null
gcloud pubsub subscriptions create "${P}-uploads-push" --topic="${P}-uploads" --push-endpoint="${WORKER_URL}/pubsub" \
  --push-auth-service-account="excelrag-push@${PROJECT_ID}.iam.gserviceaccount.com" --ack-deadline=600 \
  --min-retry-delay=10s --max-retry-delay=600s --dead-letter-topic="${P}-uploads-dlq" --max-delivery-attempts=5 2>/dev/null || true

echo "== 5. API in every region (JWT verified in-app; only the load balancer can reach it)"
for r in $API_REGIONS; do
  gcloud run deploy "${P}-api" --image="$IMAGE" --region="$r" --service-account="$SA_API" \
    --ingress=internal-and-cloud-load-balancing --allow-unauthenticated \
    --set-env-vars="SERVICE=api,AUTH_MODE=jwt,JWT_AUDIENCE=${JWT_AUDIENCE},JWT_ISSUER=https://securetoken.google.com/${JWT_AUDIENCE},TENANT_DB_CACHE_MB=1536,${ENV}" \
    --cpu=2 --memory=4Gi --concurrency=80 --timeout=120 --min-instances=2 --max-instances=1000 --cpu-boost
  gcloud compute network-endpoint-groups create "${P}-neg-${r}" --region="$r" \
    --network-endpoint-type=serverless --cloud-run-service="${P}-api" 2>/dev/null || true
done

echo "== 6. Global HTTPS load balancer (nearest healthy region wins) + Cloud Armor per-caller rate limit"
gcloud compute security-policies create "${P}-armor" 2>/dev/null || true
gcloud compute security-policies rules create 1000 --security-policy="${P}-armor" \
  --expression="true" --action=throttle --rate-limit-threshold-count="$RATE_PER_MIN" \
  --rate-limit-threshold-interval-sec=60 --conform-action=allow --exceed-action=deny-429 \
  --enforce-on-key=HTTP-HEADER --enforce-on-key-name=Authorization 2>/dev/null || true
gcloud compute backend-services create "${P}-api-backend" --global --load-balancing-scheme=EXTERNAL_MANAGED \
  --security-policy="${P}-armor" 2>/dev/null || true
for r in $API_REGIONS; do
  gcloud compute backend-services add-backend "${P}-api-backend" --global \
    --network-endpoint-group="${P}-neg-${r}" --network-endpoint-group-region="$r" 2>/dev/null || true
done
gcloud compute url-maps create "${P}-urlmap" --default-service="${P}-api-backend" 2>/dev/null || true
gcloud compute ssl-certificates create "${P}-cert" --domains="$DOMAIN" --global 2>/dev/null || true
gcloud compute target-https-proxies create "${P}-proxy" --url-map="${P}-urlmap" --ssl-certificates="${P}-cert" 2>/dev/null || true
gcloud compute addresses create "${P}-ip" --global 2>/dev/null || true
gcloud compute forwarding-rules create "${P}-https" --global --load-balancing-scheme=EXTERNAL_MANAGED \
  --address="${P}-ip" --target-https-proxy="${P}-proxy" --ports=443 2>/dev/null || true

echo "== Done. Point DNS ${DOMAIN} -> $(gcloud compute addresses describe "${P}-ip" --global --format='value(address)')"
echo "   Issue tenant JWTs with claims {tenant_id, cell: \"${CELL_ID}\"}; clients call https://${DOMAIN}."
