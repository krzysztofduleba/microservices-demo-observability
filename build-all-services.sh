#!/bin/bash
set -e

REGISTRY="europe-central2-docker.pkg.dev/km-observability/microservices-demo"
PLATFORM="linux/amd64"

# Services to build (excluding loadgenerator which uses public image)
SERVICES=(
    "adservice:src/adservice"
    "checkoutservice:src/checkoutservice"
    "currencyservice:src/currencyservice"
    "frontend:src/frontend"
    "paymentservice:src/paymentservice"
    "productcatalogservice:src/productcatalogservice"
    "recommendationservice:src/recommendationservice"
    "shippingservice:src/shippingservice"
)

echo "Building and pushing all instrumented services..."
echo "Registry: $REGISTRY"
echo "Platform: $PLATFORM"
echo ""

for service_info in "${SERVICES[@]}"; do
    IFS=':' read -r name path <<< "$service_info"
    echo "=========================================="
    echo "Building $name from $path"
    echo "=========================================="
    
    docker build --platform "$PLATFORM" \
        -t "$REGISTRY/$name:latest" \
        "/Users/mlukaczy/microservices-demo-observability/$path"
    
    echo "Pushing $name..."
    docker push "$REGISTRY/$name:latest"
    
    echo "$name done!"
    echo ""
done

echo "All services built and pushed successfully!"
