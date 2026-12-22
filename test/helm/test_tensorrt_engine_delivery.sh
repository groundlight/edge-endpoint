#!/usr/bin/env bash
# Render-time assertions for TensorRT engine delivery: INFERENCE_MODE and the GL_TENSORRT_ENGINE_* request settings on
# the model updater, and the trt-runtime-probe Job. No cluster required — only helm template.

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
CHART="${ROOT}/deploy/helm/groundlight-edge-endpoint"
TOKEN="dummy-token"

fail=0
pass=0

if [[ ! -d "${CHART}/charts" ]] || [[ -z "$(ls -A "${CHART}/charts" 2>/dev/null || true)" ]]; then
  echo "Fetching chart dependencies..."
  helm dependency update "$CHART"
fi

render() {
  helm template test "$CHART" --set "groundlightApiToken=${TOKEN}" --set inferenceTag=abc123-main "$@"
}

# Needles may span lines, so match a literal substring: grep -F would split them into OR'd patterns.
assert_contains() {
  local label="$1" haystack="$2" needle="$3"
  if [[ $haystack == *"$needle"* ]]; then
    echo "OK  $label"
    pass=$((pass + 1))
  else
    echo "FAIL $label: missing '$needle'"
    fail=$((fail + 1))
  fi
}

assert_not_contains() {
  local label="$1" haystack="$2" needle="$3"
  if [[ $haystack == *"$needle"* ]]; then
    echo "FAIL $label: unexpected '$needle'"
    fail=$((fail + 1))
  else
    echo "OK  $label"
    pass=$((pass + 1))
  fi
}

assert_equal() {
  local label="$1" expected="$2" actual="$3"
  if [[ "$expected" == "$actual" ]]; then
    echo "OK  $label"
    pass=$((pass + 1))
  else
    echo "FAIL $label: renders differ"
    diff <(echo "$expected") <(echo "$actual") | head -20 || true
    fail=$((fail + 1))
  fi
}

assert_render_fails() {
  local label="$1" expected="$2"
  shift 2
  local err
  if err="$(render "$@" 2>&1)"; then
    echo "FAIL $label: expected helm template to fail"
    fail=$((fail + 1))
  elif grep -qF -- "$expected" <<<"$err"; then
    echo "OK  $label"
    pass=$((pass + 1))
  else
    echo "FAIL $label: failed without '$expected':"
    echo "$err" | tail -5
    fail=$((fail + 1))
  fi
}

# The inference-model-updater container's env.
updater_env() { awk '/^      - name: inference-model-updater/ {f = 1} f && /^        volumeMounts:/ {exit} f' <<<"$1"; }
# Everything up to the inference template ConfigMap's end.
inference_template() { awk '/^  inference_deployment_template.yaml: \|/ {f = 1} f && /^---/ {exit} f' <<<"$1"; }
# The probe Job.
probe_job() { awk '/^# Source: / {s = /trt-runtime-probe.yaml/} s && /^kind: Job/ {f = 1} f && /^---/ {exit} f' <<<"$1"; }

env_entry() { printf -- '- name: %s\n          value: %s' "$1" "$2"; }

TRT="--set inferenceServer=triton --set inferenceMode=tensorrt"

# Python mode: the updater learns the mode and nothing else; no probe.
for args in "" "--set inferenceServer=triton" "--set inferenceServer=fastapi --set inferenceMode=tensorrt" \
  "$TRT --set inferenceFlavor=cpu" "--set inferenceServer=fastapi --set inferenceMode=tensorrt --set inferenceTag=jetson"; do
  # shellcheck disable=SC2086
  out="$(render $args --set tensorrt.enginePrecision=fp32)"
  env="$(updater_env "$out")"
  assert_contains "updater gets INFERENCE_MODE=python [${args:-defaults}]" "$env" "$(env_entry INFERENCE_MODE '"python"')"
  assert_not_contains "no engine settings in python mode [${args:-defaults}]" "$env" "GL_TENSORRT_ENGINE_"
  assert_not_contains "no runtime probe in python mode [${args:-defaults}]" "$out" "trt-runtime-probe"
done

# tensorrt mode: the chart defaults, no precision unless set.
# shellcheck disable=SC2086
out="$(render $TRT)"
env="$(updater_env "$out")"
assert_contains "updater gets INFERENCE_MODE=tensorrt" "$env" "$(env_entry INFERENCE_MODE '"tensorrt"')"
assert_contains "default opt batch" "$env" "$(env_entry GL_TENSORRT_ENGINE_OPT_BATCH_SIZE '"4"')"
assert_contains "default max batch" "$env" "$(env_entry GL_TENSORRT_ENGINE_MAX_BATCH_SIZE '"8"')"
assert_not_contains "no precision by default (server default)" "$env" "GL_TENSORRT_ENGINE_PRECISION"
assert_not_contains "engine settings stay off the inference pods" "$(inference_template "$out")" "GL_TENSORRT_ENGINE_"
default_template="$(inference_template "$out")"

# shellcheck disable=SC2086
out="$(render $TRT --set tensorrt.engineBatch.opt=8 --set tensorrt.engineBatch.max=16 --set tensorrt.enginePrecision=fp32)"
env="$(updater_env "$out")"
assert_contains "opt batch" "$env" "$(env_entry GL_TENSORRT_ENGINE_OPT_BATCH_SIZE '"8"')"
assert_contains "max batch" "$env" "$(env_entry GL_TENSORRT_ENGINE_MAX_BATCH_SIZE '"16"')"
assert_contains "precision" "$env" "$(env_entry GL_TENSORRT_ENGINE_PRECISION fp32)"
assert_equal "engine settings don't change the inference pod template" "$default_template" "$(inference_template "$out")"

# shellcheck disable=SC2086
env="$(updater_env "$(render $TRT --set tensorrt.engineBatch.opt=1 --set tensorrt.engineBatch.max=1 \
  --set tensorrt.enginePrecision=fp16)")"
assert_contains "opt = max = 1" "$env" "$(env_entry GL_TENSORRT_ENGINE_MAX_BATCH_SIZE '"1"')"
assert_contains "fp16" "$env" "$(env_entry GL_TENSORRT_ENGINE_PRECISION fp16)"
# shellcheck disable=SC2086
env="$(updater_env "$(render $TRT --set tensorrt.engineBatch.opt=256 --set tensorrt.engineBatch.max=256)")"
assert_contains "max 256" "$env" "$(env_entry GL_TENSORRT_ENGINE_MAX_BATCH_SIZE '"256"')"
# shellcheck disable=SC2086
env="$(updater_env "$(render $TRT --set tensorrt=null)")"
assert_contains "a missing tensorrt block means the defaults" "$env" \
  "$(env_entry GL_TENSORRT_ENGINE_OPT_BATCH_SIZE '"4"')
        $(env_entry GL_TENSORRT_ENGINE_MAX_BATCH_SIZE '"8"')"

# The runtime probe.
# shellcheck disable=SC2086
out="$(render $TRT)"
job="$(probe_job "$out")"
assert_contains "probe ConfigMap ships the script" "$out" "  trt_runtime_probe.py: |-"
assert_contains "probe Job" "$job" "name: edge-endpoint-trt-runtime-probe-"
assert_contains "probe runs the triton image" "$job" "image: 767397850842.dkr.ecr.us-west-2.amazonaws.com/gl-edge-inference:abc123-main-triton"
assert_contains "probe uses the nvidia runtime" "$job" "runtimeClassName: nvidia"
assert_contains "probe sees every GPU" "$job" $'- name: NVIDIA_VISIBLE_DEVICES\n          value: all'
assert_contains "probe writes onto the PVC" "$job" $'claimName: edge-endpoint-pvc'
assert_contains "probe writes the file the updater reads" "$job" "/opt/groundlight/edge/serving/model-repo/.trt-runtime.json"
assert_contains "probe pulls with the registry credentials" "$job" "- name: registry-credentials"
assert_not_contains "probe is not a hook" "$job" "helm.sh/hook"
job_name="$(grep -m1 'name: edge-endpoint-trt-runtime-probe-' <<<"$job")"
# shellcheck disable=SC2086
assert_not_contains "a new image gets a new probe Job" "$(probe_job "$(render $TRT --set inferenceTag=def456-main)")" \
  "$job_name"
# shellcheck disable=SC2086
assert_contains "the same render keeps the Job name" "$(probe_job "$(render $TRT)")" "$job_name"

# shellcheck disable=SC2086
job="$(probe_job "$(render $TRT --set nvidiaRuntimeClass=false --set registryCredentials.enabled=false \
  --set 'inferenceDeployment.tolerations[0].key=gpu' --set 'inferenceDeployment.tolerations[0].operator=Exists' \
  --set 'inferenceDeployment.resources.limits.nvidia\.com/gpu=1')")"
assert_not_contains "no runtime class when nvidiaRuntimeClass=false" "$job" "runtimeClassName"
assert_not_contains "no pull secret without registry credentials" "$job" "imagePullSecrets"
assert_contains "probe tolerates what inference pods tolerate" "$job" "- key: gpu"
assert_contains "probe is scheduled like inference pods" "$job" "nvidia.com/gpu: 1"

assert_render_fails "opt above max" "tensorrt.engineBatch must satisfy 1 <= opt <= max <= 256, got opt=9 max=8" \
  $TRT --set tensorrt.engineBatch.opt=9
assert_render_fails "max above 256" "tensorrt.engineBatch must satisfy 1 <= opt <= max <= 256, got opt=4 max=257" \
  $TRT --set tensorrt.engineBatch.max=257
assert_render_fails "opt 0" "tensorrt.engineBatch.opt must be an integer from 1 to 999999999, got 0" \
  $TRT --set tensorrt.engineBatch.opt=0
assert_render_fails "fractional max" 'tensorrt.engineBatch.max must be an integer from 1 to 999999999, got "8.5"' \
  $TRT --set tensorrt.engineBatch.max=8.5
assert_render_fails "unknown precision" 'tensorrt.enginePrecision must be "fp16", "fp32" or null, got "int8"' \
  $TRT --set tensorrt.enginePrecision=int8
assert_render_fails "precision is case-sensitive" 'tensorrt.enginePrecision must be "fp16", "fp32" or null' \
  $TRT --set tensorrt.enginePrecision=FP16
assert_render_fails "invalid engine settings fail in python mode too" "tensorrt.engineBatch must satisfy" \
  --set tensorrt.engineBatch.opt=16

echo
echo "Passed: $pass  Failed: $fail"
if [[ "$fail" -ne 0 ]]; then
  exit 1
fi
echo "All TensorRT engine delivery render assertions passed."
