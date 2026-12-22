#!/usr/bin/env bash
# Render-time assertions for the tensorrt.* values (GL_TENSORRT_* tuning on Triton inference pods in tensorrt mode).
# No cluster required — only helm template.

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
  expected="$(mask_render_time "$expected")"
  actual="$(mask_render_time "$actual")"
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

# The edge deployment stamps the render time into one env value, so whole renders compare without it.
mask_render_time() { sed -E 's/"[0-9]+-[0-9]{9,}"/"<revision>-<render time>"/' <<<"$1"; }

# Everything up to the inference template ConfigMap's end.
inference_template() { awk '/^  inference_deployment_template.yaml: \|/ {f = 1} f && /^---/ {exit} f' <<<"$1"; }

env_entry() { printf -- '- name: %s\n              value: %s' "$1" "$2"; }

TRT="--set inferenceServer=triton --set inferenceMode=tensorrt"
ALL_SET="--set tensorrt.postDevice=cuda --set tensorrt.postInstances=2 --set tensorrt.postThreads=3
  --set tensorrt.engineQueueDelayUs=0 --set tensorrt.postQueueDelayUs=500"

# Unset values add nothing, so the default render (and the pod template checksum) doesn't change.
for args in "" "--set inferenceServer=triton" "$TRT" "$TRT --set gpuSharing=mps"; do
  # shellcheck disable=SC2086
  default="$(render $args)"
  assert_not_contains "no GL_TENSORRT_* by default [${args:-defaults}]" "$(inference_template "$default")" "GL_TENSORRT_"
  # shellcheck disable=SC2086
  assert_equal "explicit nulls render like the default [${args:-defaults}]" "$default" \
    "$(render $args --set tensorrt.postDevice=null --set tensorrt.postInstances=null --set tensorrt.postThreads=null \
      --set tensorrt.engineQueueDelayUs=null --set tensorrt.postQueueDelayUs=null)"
  # shellcheck disable=SC2086
  assert_equal "a missing tensorrt block renders like the default [${args:-defaults}]" "$default" \
    "$(render $args --set tensorrt=null)"
done

# Each value renders as its launcher variable in tensorrt mode.
# shellcheck disable=SC2086
template="$(inference_template "$(render $TRT $ALL_SET)")"
assert_contains "postDevice" "$template" "$(env_entry GL_TENSORRT_POST_DEVICE cuda)"
assert_contains "postInstances" "$template" "$(env_entry GL_TENSORRT_POST_INSTANCES '"2"')"
assert_contains "postThreads" "$template" "$(env_entry GL_TENSORRT_POST_THREADS '"3"')"
assert_contains "engineQueueDelayUs (0 is set, not unset)" "$template" \
  "$(env_entry GL_TENSORRT_ENGINE_QUEUE_DELAY_US '"0"')"
assert_contains "postQueueDelayUs" "$template" "$(env_entry GL_TENSORRT_POST_QUEUE_DELAY_US '"500"')"
assert_contains "tuning follows INFERENCE_MODE" "$template" \
  "$(env_entry INFERENCE_MODE '"tensorrt"')
            $(env_entry GL_TENSORRT_POST_DEVICE cuda)"

# shellcheck disable=SC2086
template="$(inference_template "$(render $TRT --set tensorrt.postInstances=4)")"
assert_contains "one value alone" "$template" "$(env_entry GL_TENSORRT_POST_INSTANCES '"4"')"
assert_not_contains "only the set value renders" "$template" "GL_TENSORRT_POST_DEVICE"

# shellcheck disable=SC2086
template="$(inference_template "$(render $TRT --set gpuSharing=mps --set tensorrt.postDevice=cuda)")"
assert_contains "cuda edge_post with mps" "$template" "$(env_entry GL_TENSORRT_POST_DEVICE cuda)"
assert_contains "cuda edge_post keeps the mps env" "$template" "- name: CUDA_MPS_PIPE_DIRECTORY"

# Numbers from a values file arrive as float64; digit strings from --set-string are accepted too.
VALUES_TMP="$(mktemp -d)"
trap 'rm -rf "$VALUES_TMP"' EXIT
printf 'tensorrt:\n  engineQueueDelayUs: 1000000\n  postInstances: 2\n' > "$VALUES_TMP/values.yaml"
# shellcheck disable=SC2086
template="$(inference_template "$(render $TRT -f "$VALUES_TMP/values.yaml")")"
assert_contains "large values-file integer renders in full" "$template" \
  "$(env_entry GL_TENSORRT_ENGINE_QUEUE_DELAY_US '"1000000"')"
assert_contains "values-file integer" "$template" "$(env_entry GL_TENSORRT_POST_INSTANCES '"2"')"
# shellcheck disable=SC2086
template="$(inference_template "$(render $TRT --set-string tensorrt.postThreads=3)")"
assert_contains "digit string" "$template" "$(env_entry GL_TENSORRT_POST_THREADS '"3"')"

# Wherever the mode resolves to python, the values are ignored.
for args in "--set inferenceServer=triton" "--set inferenceServer=triton --set inferenceMode=python" \
  "--set inferenceServer=fastapi --set inferenceMode=tensorrt" \
  "--set inferenceServer=triton --set inferenceMode=tensorrt --set inferenceFlavor=cpu" \
  "--set inferenceServer=fastapi --set inferenceMode=tensorrt --set inferenceTag=jetson"; do
  # shellcheck disable=SC2086
  out="$(render $args $ALL_SET)"
  assert_not_contains "ignored in python mode [$args]" "$(inference_template "$out")" "GL_TENSORRT_"
  # shellcheck disable=SC2086
  assert_equal "python mode renders like unset [$args]" "$(render $args)" "$out"
done

assert_render_fails "unknown postDevice" 'tensorrt.postDevice must be "cpu" or "cuda", got "gpu"' \
  $TRT --set tensorrt.postDevice=gpu
assert_render_fails "postDevice is case-sensitive" 'tensorrt.postDevice must be "cpu" or "cuda"' \
  $TRT --set tensorrt.postDevice=CUDA
assert_render_fails "postInstances 0" "tensorrt.postInstances must be an integer from 1 to 999999999, got 0" \
  $TRT --set tensorrt.postInstances=0
assert_render_fails "postThreads 0" "tensorrt.postThreads must be an integer from 1 to 999999999, got 0" \
  $TRT --set tensorrt.postThreads=0
# --set passes a fraction through as a string, a values file as a number.
assert_render_fails "fractional postInstances" 'tensorrt.postInstances must be an integer from 1 to 999999999, got "1.5"' \
  $TRT --set tensorrt.postInstances=1.5
printf 'tensorrt:\n  postThreads: 2.5\n' > "$VALUES_TMP/fraction.yaml"
assert_render_fails "fractional values-file postThreads" "tensorrt.postThreads must be an integer from 1 to 999999999, got 2.5" \
  $TRT -f "$VALUES_TMP/fraction.yaml"
assert_render_fails "negative engineQueueDelayUs" "tensorrt.engineQueueDelayUs must be an integer from 0 to 999999999, got -1" \
  $TRT --set tensorrt.engineQueueDelayUs=-1
assert_render_fails "non-numeric postQueueDelayUs" 'tensorrt.postQueueDelayUs must be an integer from 0 to 999999999, got "abc"' \
  $TRT --set tensorrt.postQueueDelayUs=abc
assert_render_fails "engineQueueDelayUs above the upper bound" \
  "tensorrt.engineQueueDelayUs must be an integer from 0 to 999999999, got 1000000000" \
  $TRT --set tensorrt.engineQueueDelayUs=1000000000
assert_render_fails "boolean postThreads" "tensorrt.postThreads must be an integer from 1 to 999999999, got true" \
  $TRT --set tensorrt.postThreads=true
assert_render_fails "invalid values fail in python mode too" "tensorrt.postInstances must be an integer from 1 to 999999999" \
  --set tensorrt.postInstances=0

# helm template skips NOTES.txt, and helm install --dry-run requires a cluster in Helm 3.
# Render NOTES.txt through helm template via a temporary wrapper template in a copy of the chart.
NOTES_TMP="$(mktemp -d)"
trap 'rm -rf "$VALUES_TMP" "$NOTES_TMP"' EXIT
cp -R "$CHART" "$NOTES_TMP/chart"
{ echo '{{- define "__notes_test" -}}'; cat "$NOTES_TMP/chart/templates/NOTES.txt"; echo '{{- end -}}'; } > "$NOTES_TMP/chart/templates/_notes_test.tpl"
printf 'notes: |\n{{- include "__notes_test" . | nindent 2 }}\n' > "$NOTES_TMP/chart/templates/notes_test.yaml"

notes() {
  helm template test "$NOTES_TMP/chart" --show-only templates/notes_test.yaml \
    --set "groundlightApiToken=${TOKEN}" --set inferenceTag=abc123-main "$@"
}
out="$(notes --set inferenceServer=triton --set tensorrt.postDevice=cuda --set tensorrt.postInstances=2)"
assert_contains "NOTES warn when set in python mode" "$out" \
  "NOTE: tensorrt values are set (postDevice, postInstances), but inference pods on this device serve python mode"
out="$(notes --set inferenceServer=fastapi --set inferenceMode=tensorrt --set tensorrt.postThreads=2)"
assert_contains "NOTES warn when tensorrt can't apply" "$out" "NOTE: tensorrt values are set (postThreads)"
# shellcheck disable=SC2086
out="$(notes $TRT --set tensorrt.postDevice=cuda)"
assert_not_contains "no NOTES warning when they apply" "$out" "tensorrt values are set"
out="$(notes --set inferenceServer=triton)"
assert_not_contains "no NOTES warning when nothing is set" "$out" "tensorrt values are set"

echo
echo "Passed: $pass  Failed: $fail"
if [[ "$fail" -ne 0 ]]; then
  exit 1
fi
echo "All tensorrt setting render assertions passed."
