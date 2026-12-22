#!/bin/bash

# This script will setup the k3s testing environment. Once you've run them you can run the
# live tests, which will hit the API service that got setup
# Altogether, you can run everything with:
# > make test-with-k3s-helm
#
# Set TEST_PROTOCOL=https to exercise the edge endpoint's default HTTPS-only configuration
# instead of the opt-in HTTP configuration. Defaults to "http" to match this script's
# historical behavior.
set -e
set -x

if [ -z "$GROUNDLIGHT_API_TOKEN" ]; then
    echo "Error: GROUNDLIGHT_API_TOKEN environment variable is not set."
    exit 1
fi

if ! command -v k3s &> /dev/null
then
    echo "Error: you must have k3s setup"
    exit 1

fi

export TEST_PROTOCOL="${TEST_PROTOCOL:-http}"
case "$TEST_PROTOCOL" in
    http)
        # HTTP is disabled by default, so opt back into it.
        export HTTP_ENABLED="true"
        ;;
    https)
        export HTTP_ENABLED="false"
        # The edge endpoint uses a self-signed TLS certificate.
        export DISABLE_TLS_VERIFY=1
        ;;
    *)
        echo "Error: TEST_PROTOCOL must be 'http' or 'https' (got '$TEST_PROTOCOL')."
        exit 1
        ;;
esac

# First create a detector to use for testing:
export DETECTOR_ID=$(uv run python test/integration/integration.py --mode create_detector)
echo "created detector with id: $DETECTOR_ID"

# set some other environment variables
# We put the tests on non-default ports and in a protocol-specific namespace so that it
# doesn't require any extra configuration to run them alongside a "default" deployment (or
# the other protocol's test run) while you're developing.
export EDGE_ENDPOINT_PORT="30108"
export EDGE_ENDPOINT_HTTPS_PORT="30109"
export DEPLOYMENT_NAMESPACE="test-with-k3s-helm-$TEST_PROTOCOL"
export INFERENCE_FLAVOR="CPU"
if [ "$TEST_PROTOCOL" = "http" ]; then
    export LIVE_TEST_ENDPOINT="http://localhost:$EDGE_ENDPOINT_PORT"
else
    export LIVE_TEST_ENDPOINT="https://localhost:$EDGE_ENDPOINT_HTTPS_PORT"
fi
export REFRESH_RATE=60 # not actually different than the default, but we may want to tweak this

# update the config for this detector, such that we always take edge answers
# but first, save the template to a temporary file
EDGE_CONFIG_FILE="/tmp/edge-config.$$.yaml"

cat > $EDGE_CONFIG_FILE <<EOF
global_config:
  refresh_rate: $REFRESH_RATE
edge_inference_configs:
  default:
    enabled: true
detectors:
  - detector_id: "$DETECTOR_ID"
    edge_inference_config: default
EOF

trap 'rm -rf "$EDGE_CONFIG_FILE"' EXIT

if [ -n "$(kubectl get namespace $DEPLOYMENT_NAMESPACE --ignore-not-found)" ]; then
    echo "Namespace $DEPLOYMENT_NAMESPACE already exists. Delete it before running this script."
    exit 1
fi

export HELM_RELEASE_NAME="$DEPLOYMENT_NAMESPACE"

export IMAGE_TAG=${IMAGE_TAG:-$(./deploy/bin/git-tag-name.sh)}
echo "Using ECR edge-endpoint image tag: $IMAGE_TAG"

# Run the helm chart
echo "Installing edge-endpoint helm chart..."
echo "INFERENCE_FLAVOR: $INFERENCE_FLAVOR"
echo "DEPLOYMENT_NAMESPACE: $DEPLOYMENT_NAMESPACE"
echo "IMAGE_TAG: $IMAGE_TAG"
echo "INFERENCE_IMAGE_TAG: $INFERENCE_IMAGE_TAG"
helm install -n default ${HELM_RELEASE_NAME} deploy/helm/groundlight-edge-endpoint \
    --dependency-update \
    --set groundlightApiToken=$GROUNDLIGHT_API_TOKEN \
    --set inferenceFlavor=$INFERENCE_FLAVOR \
    --set edgeEndpointPort=$EDGE_ENDPOINT_PORT \
    --set edgeEndpointHttpsPort=$EDGE_ENDPOINT_HTTPS_PORT \
    --set namespace=$DEPLOYMENT_NAMESPACE \
    --set edgeEndpointTag=$IMAGE_TAG \
    --set inferenceTag=$INFERENCE_IMAGE_TAG \
    --set httpEnabled=$HTTP_ENABLED \
    --set-file configFile=$EDGE_CONFIG_FILE

echo "Waiting for edge-endpoint pods to rollout..."

if ! kubectl rollout status deployment/edge-endpoint -n $DEPLOYMENT_NAMESPACE --timeout=5m; then
    echo "Error: edge-endpoint pods failed to rollout within the timeout period."
    exit 1
fi

echo "Edge-endpoint pods have successfully rolled out."

echo "Waiting for the inference deployments to rollout (inferencemodel-primary-$DETECTOR_ID) and (inferencemodel-oodd-$DETECTOR_ID)..."

export DETECTOR_ID_WITH_DASHES=$(echo ${DETECTOR_ID//_/-} | tr '[:upper:]' '[:lower:]')

# Poll for both inference deployments to be created by the edge-endpoint pod
# (its model_updater creates them on its refresh_rate cycle, so it can take up
# to refresh_rate seconds). Replaces a flat `sleep 60` that wasted that time on
# the happy path.
echo "Waiting for inference deployments to be created..."
deploy_timeout=$((2 * REFRESH_RATE))
deploy_end=$(($(date +%s) + deploy_timeout))
deployments_exist=false
while [ $(date +%s) -lt $deploy_end ]; do
    if kubectl get deployment/inferencemodel-primary-$DETECTOR_ID_WITH_DASHES -n $DEPLOYMENT_NAMESPACE >/dev/null 2>&1 \
       && kubectl get deployment/inferencemodel-oodd-$DETECTOR_ID_WITH_DASHES -n $DEPLOYMENT_NAMESPACE >/dev/null 2>&1; then
        echo "Inference deployments exist."
        deployments_exist=true
        break
    fi
    sleep 2
done

if [ "$deployments_exist" != "true" ]; then
    echo "Error: inference deployments did not appear within ${deploy_timeout}s." \
         "edge-endpoint's model_updater may have failed to create them. Dumping diagnostics..."
    kubectl get pods -n $DEPLOYMENT_NAMESPACE
    kubectl logs deployment/edge-endpoint -c inference-model-updater -n $DEPLOYMENT_NAMESPACE --tail=200 || true
    exit 1
fi

echo "Describing the inferencemodel pod (inferencemodel-primary-$DETECTOR_ID_WITH_DASHES)..."
kubectl describe pod -l app=inferencemodel-primary-$DETECTOR_ID_WITH_DASHES -n $DEPLOYMENT_NAMESPACE

echo "Describing the inferencemodel pod (inferencemodel-oodd-$DETECTOR_ID_WITH_DASHES)..."
kubectl describe pod -l app=inferencemodel-oodd-$DETECTOR_ID_WITH_DASHES -n $DEPLOYMENT_NAMESPACE

# Run both readiness waits in parallel. Use `kubectl wait --for=condition=Available` rather than
# `kubectl rollout status`, because `rollout status` aborts at Kubernetes' default 600s
# progressDeadlineSeconds, which pulling the ~30 GB inference image can exceed on a CI runner.
kubectl wait --for=condition=Available deployment/inferencemodel-primary-$DETECTOR_ID_WITH_DASHES \
    -n $DEPLOYMENT_NAMESPACE --timeout=20m &
primary_pid=$!

kubectl wait --for=condition=Available deployment/inferencemodel-oodd-$DETECTOR_ID_WITH_DASHES \
    -n $DEPLOYMENT_NAMESPACE --timeout=20m &
oodd_pid=$!

set +e  # Temporarily disable exit on error to wait for both background jobs to finish
wait $primary_pid
primary_status=$?
wait $oodd_pid
oodd_status=$?
set -e  # Re-enable exit on error

if [ $primary_status -ne 0 ] || [ $oodd_status -ne 0 ]; then
    set +e  # Disable exit on error so all the diagnostic information available gets printed
    echo "Error: One or both inference deployments for detector $DETECTOR_ID failed to rollout within the timeout period."
    echo "Dumping a bunch of diagnostic information..."
    kubectl -n $DEPLOYMENT_NAMESPACE describe deployment/inferencemodel-primary-$DETECTOR_ID_WITH_DASHES
    kubectl -n $DEPLOYMENT_NAMESPACE logs deployment/inferencemodel-primary-$DETECTOR_ID_WITH_DASHES
    kubectl -n $DEPLOYMENT_NAMESPACE describe deployment/inferencemodel-oodd-$DETECTOR_ID_WITH_DASHES
    kubectl -n $DEPLOYMENT_NAMESPACE logs deployment/inferencemodel-oodd-$DETECTOR_ID_WITH_DASHES
    exit 1
fi

echo "Inference deployment for detector $DETECTOR_ID has successfully rolled out."

echo "Running the Helm tests..."

helm test -n default ${HELM_RELEASE_NAME} --hide-notes

echo "Helm tests completed successfully."

export EDGE_SETUP=1 # Setting this to 1 will make the integration tests use the edge endpoint
./test/integration/run_tests.sh

# cleanup
echo "Deleting helm deployment..."
helm uninstall ${HELM_RELEASE_NAME} -n default

echo "Waiting for namespace $DEPLOYMENT_NAMESPACE to terminate..."
if ! kubectl wait --for=delete namespace/$DEPLOYMENT_NAMESPACE --timeout=5m; then
    echo "Error: namespace $DEPLOYMENT_NAMESPACE failed to terminate within the timeout period."
    exit 1
fi

echo "Namespace $DEPLOYMENT_NAMESPACE has been successfully deleted."
echo "Test completed successfully."
