#!/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
IMAGE_NAME="${IMAGE_NAME:-trace-validator}"
IMAGE_TAG="${IMAGE_TAG:-latest}"
REGISTRY="${REGISTRY:-}"

echo "=== Building Trace Validator ==="

# Build Docker image
if [ -n "$REGISTRY" ]; then
    FULL_IMAGE="${REGISTRY}/${IMAGE_NAME}:${IMAGE_TAG}"
else
    FULL_IMAGE="${IMAGE_NAME}:${IMAGE_TAG}"
fi

echo "Building image: ${FULL_IMAGE}"
docker build -t "${FULL_IMAGE}" "${SCRIPT_DIR}"

# Push if registry is specified
if [ -n "$REGISTRY" ]; then
    echo "Pushing image to registry..."
    docker push "${FULL_IMAGE}"
fi

echo ""
echo "=== Deploying to Kubernetes ==="

# Update kustomization with the correct image
cd "${SCRIPT_DIR}/kubernetes"

if [ -n "$REGISTRY" ]; then
    kustomize edit set image "trace-validator=${FULL_IMAGE}"
fi

# Apply manifests
echo "Applying Kubernetes manifests..."
kubectl apply -k .

echo ""
echo "=== Deployment Complete ==="
echo ""
echo "To check logs:"
echo "  kubectl logs -f -n observability deployment/trace-validator"
echo ""
echo "To run manual validation job:"
echo "  kubectl apply -f ${SCRIPT_DIR}/kubernetes/job-manual.yaml"
echo "  kubectl logs -f -n observability job/trace-validator-manual"
echo ""
echo "To delete the manual job (required before re-running):"
echo "  kubectl delete -f ${SCRIPT_DIR}/kubernetes/job-manual.yaml"
