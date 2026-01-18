#!/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

PROJECT_ID="km-observability"
REGION="europe-central2"
CLUSTER_NAME="demo-cluster"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT_ID}/microservices-demo/trace-validator:latest"

echo "=== Configuration ==="
echo "PROJECT_ID: ${PROJECT_ID}"
echo "REGION: ${REGION}"
echo "CLUSTER_NAME: ${CLUSTER_NAME}"
echo "IMAGE: ${IMAGE}"
echo ""

cd "${SCRIPT_DIR}"

echo "=== Building image ==="
docker build -t ${IMAGE} .

echo ""
echo "=== Configuring Docker for Artifact Registry ==="
gcloud auth configure-docker ${REGION}-docker.pkg.dev --quiet

echo ""
echo "=== Pushing to Artifact Registry ==="
docker push ${IMAGE}

echo ""
echo "=== Connecting to GKE ==="
gcloud container clusters get-credentials ${CLUSTER_NAME} --region ${REGION}-a --project ${PROJECT_ID}

echo ""
echo "=== Deploying ==="
cd kubernetes
kustomize edit set image trace-validator=${IMAGE}
kubectl create namespace observability --dry-run=client -o yaml | kubectl apply -f -
kubectl apply -k .

echo ""
echo "=== Deployment status ==="
kubectl rollout status deployment/trace-validator -n observability --timeout=120s

echo ""
echo "=== Done ==="
kubectl get pods -n observability -l app=trace-validator

echo ""
echo "To view logs:"
echo "  kubectl logs -f -n observability deployment/trace-validator"
echo ""
echo "To access metrics:"
echo "  kubectl port-forward -n observability svc/trace-validator 8080:8080"
echo "  curl http://localhost:8080/metrics"
