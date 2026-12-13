#!/usr/bin/env bash
# One-time provisioning of the whole stack with gcloud/bq (idempotent: safe to re-run).
set -euo pipefail

PROJECT_ID="${PROJECT_ID:?set PROJECT_ID}"
REGION="${REGION:-us-central1}"
BQ_LOCATION="${BQ_LOCATION:-US}"
PREFIX="${PREFIX:-excelrag}"
RAW_BUCKET="${RAW_BUCKET:-${PROJECT_ID}-${PREFIX}-raw}"
ASSET_BUCKET="${ASSET_BUCKET:-${PROJECT_ID}-${PREFIX}-assets}"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/${PREFIX}/excelrag:latest"
SA_WORKER="${PREFIX}-worker@${PROJECT_ID}.iam.gserviceaccount.com"
SA_API="${PREFIX}-api@${PROJECT_ID}.iam.gserviceaccount.com"
SA_PUSH="${PREFIX}-push@${PROJECT_ID}.iam.gserviceaccount.com"
PROJECT_NUMBER="$(gcloud projects describe "$PROJECT_ID" --format='value(projectNumber)')"

gcloud config set project "$PROJECT_ID"

echo "== 1. APIs"
gcloud services enable run.googleapis.com aiplatform.googleapis.com bigquery.googleapis.com \
  storage.googleapis.com pubsub.googleapis.com artifactregistry.googleapis.com cloudbuild.googleapis.com \
  apigateway.googleapis.com servicecontrol.googleapis.com servicemanagement.googleapis.com

echo "== 2. Buckets (uniform access, versioning on raw for audit/rollback)"
gcloud storage buckets create "gs://${RAW_BUCKET}" --location="$REGION" --uniform-bucket-level-access 2>/dev/null || true
gcloud storage buckets create "gs://${ASSET_BUCKET}" --location="$REGION" --uniform-bucket-level-access 2>/dev/null || true
gcloud storage buckets update "gs://${RAW_BUCKET}" --versioning

echo "== 3. Service accounts (least privilege, one per service)"
for sa in worker api push; do
  gcloud iam service-accounts create "${PREFIX}-${sa}" 2>/dev/null || true
done
for role in roles/bigquery.dataEditor roles/bigquery.jobUser roles/aiplatform.user; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:${SA_WORKER}" --role="$role" -q >/dev/null
done
for role in roles/bigquery.dataViewer roles/bigquery.jobUser roles/aiplatform.user; do
  gcloud projects add-iam-policy-binding "$PROJECT_ID" --member="serviceAccount:${SA_API}" --role="$role" -q >/dev/null
done
gcloud storage buckets add-iam-policy-binding "gs://${RAW_BUCKET}" --member="serviceAccount:${SA_WORKER}" --role=roles/storage.objectViewer -q >/dev/null
gcloud storage buckets add-iam-policy-binding "gs://${RAW_BUCKET}" --member="serviceAccount:${SA_API}" --role=roles/storage.objectCreator -q >/dev/null
gcloud storage buckets add-iam-policy-binding "gs://${ASSET_BUCKET}" --member="serviceAccount:${SA_WORKER}" --role=roles/storage.objectAdmin -q >/dev/null
gcloud storage buckets add-iam-policy-binding "gs://${ASSET_BUCKET}" --member="serviceAccount:${SA_API}" --role=roles/storage.objectViewer -q >/dev/null

echo "== 4. Artifact Registry + image"
gcloud artifacts repositories create "$PREFIX" --repository-format=docker --location="$REGION" 2>/dev/null || true
gcloud builds submit --tag "$IMAGE" .

echo "== 5. BigQuery core dataset + tables (uses your gcloud ADC; needs: pip install -r requirements.txt)"
PYTHONPATH=src GOOGLE_CLOUD_PROJECT="$PROJECT_ID" BQ_LOCATION="$BQ_LOCATION" BQ_DATASET_PREFIX="$PREFIX" \
  python3 -m excelrag.cli bootstrap

# Vertex endpoint: Gemini 4 and gemini-embedding-2 are served on global/us/eu, not single regions.
VERTEX_LOCATION="${VERTEX_LOCATION:-global}"
COMMON_ENV="GOOGLE_CLOUD_PROJECT=${PROJECT_ID},GOOGLE_CLOUD_LOCATION=${VERTEX_LOCATION},LLM_MODEL=${LLM_MODEL:-gemini-4-hydrogen},BQ_LOCATION=${BQ_LOCATION},BQ_DATASET_PREFIX=${PREFIX},RAW_BUCKET=${RAW_BUCKET},ASSET_BUCKET=${ASSET_BUCKET}"

echo "== 6. Ingestion worker (private; only Pub/Sub can call it)"
gcloud run deploy "${PREFIX}-worker" --image="$IMAGE" --region="$REGION" --service-account="$SA_WORKER" \
  --no-allow-unauthenticated --set-env-vars="SERVICE=worker,${COMMON_ENV}" \
  --cpu=2 --memory=4Gi --concurrency=4 --timeout=900 --min-instances=0 --max-instances=200

echo "== 7. Public API (behind API Gateway; tenant comes from verified JWT claims)"
gcloud run deploy "${PREFIX}-api" --image="$IMAGE" --region="$REGION" --service-account="$SA_API" \
  --no-allow-unauthenticated --set-env-vars="SERVICE=api,AUTH_MODE=gateway,${COMMON_ENV}" \
  --cpu=1 --memory=1Gi --concurrency=40 --timeout=120 --min-instances=1 --max-instances=1000

echo "== 8. Event wiring: GCS -> Pub/Sub -> worker, with retries and a dead-letter topic"
gcloud pubsub topics create "${PREFIX}-uploads" 2>/dev/null || true
gcloud pubsub topics create "${PREFIX}-uploads-dlq" 2>/dev/null || true
gcloud pubsub subscriptions create "${PREFIX}-uploads-dlq-sub" --topic="${PREFIX}-uploads-dlq" 2>/dev/null || true
gcloud storage buckets notifications create "gs://${RAW_BUCKET}" --topic="${PREFIX}-uploads" \
  --event-types=OBJECT_FINALIZE --object-prefix=tenants/ --payload-format=json 2>/dev/null || true
gcloud run services add-iam-policy-binding "${PREFIX}-worker" --region="$REGION" \
  --member="serviceAccount:${SA_PUSH}" --role=roles/run.invoker -q >/dev/null
WORKER_URL="$(gcloud run services describe "${PREFIX}-worker" --region="$REGION" --format='value(status.url)')"
gcloud pubsub subscriptions create "${PREFIX}-uploads-push" --topic="${PREFIX}-uploads" \
  --push-endpoint="${WORKER_URL}/pubsub" --push-auth-service-account="$SA_PUSH" \
  --ack-deadline=600 --min-retry-delay=10s --max-retry-delay=600s \
  --dead-letter-topic="${PREFIX}-uploads-dlq" --max-delivery-attempts=5 2>/dev/null || true
PUBSUB_SA="service-${PROJECT_NUMBER}@gcp-sa-pubsub.iam.gserviceaccount.com"
gcloud pubsub topics add-iam-policy-binding "${PREFIX}-uploads-dlq" --member="serviceAccount:${PUBSUB_SA}" --role=roles/pubsub.publisher -q >/dev/null
gcloud pubsub subscriptions add-iam-policy-binding "${PREFIX}-uploads-push" --member="serviceAccount:${PUBSUB_SA}" --role=roles/pubsub.subscriber -q >/dev/null

echo "== Done. Next: deploy API Gateway with infra/gateway/openapi.yaml (see README)."
echo "   Upload test: PYTHONPATH=src python -m excelrag.cli upload sample_data/retail_demo.xlsx --tenant demo"
