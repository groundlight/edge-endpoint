#!/usr/bin/env bash
# Render-time assertions for the inferenceMode value (Triton inference pods serving a TensorRT engine).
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
    diff <(echo "$expected") <(echo "$actual") | head -20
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

# python is the default, and renders exactly as if the value didn't exist.
for server in fastapi triton; do
  default="$(render --set inferenceServer=$server)"
  assert_not_contains "no INFERENCE_MODE by default ($server)" "$(inference_template "$default")" "INFERENCE_MODE"
  assert_not_contains "no mode annotation by default ($server)" "$default" "groundlight.dev/inference-mode"
  assert_equal "python renders like the default ($server)" "$default" \
    "$(render --set inferenceServer=$server --set inferenceMode=python)"
  assert_equal "unset renders like the default ($server)" "$default" \
    "$(render --set inferenceServer=$server --set inferenceMode=null)"
done

out="$(render --set inferenceServer=triton --set inferenceMode=tensorrt)"
template="$(inference_template "$out")"
assert_contains "tensorrt pod env" "$template" $'- name: INFERENCE_MODE\n              value: "tensorrt"'
assert_contains "tensorrt pod annotation" "$template" 'groundlight.dev/inference-mode: "tensorrt"'
assert_contains "tensorrt still runs the triton image" "$template" "gl-edge-inference:abc123-main-triton"

out="$(render --set inferenceServer=triton --set inferenceMode=tensorrt --set gpuSharing=mps)"
template="$(inference_template "$out")"
assert_contains "tensorrt with mps keeps the mps env" "$template" "- name: CUDA_MPS_PIPE_DIRECTORY"
assert_contains "tensorrt with mps env" "$template" $'- name: INFERENCE_MODE\n              value: "tensorrt"'

# tensorrt only applies to Triton pods on x86_64 GPU devices; elsewhere it renders as python, without failing.
for args in "--set inferenceServer=fastapi" "--set inferenceServer=triton --set inferenceFlavor=cpu" \
  "--set inferenceServer=fastapi --set inferenceTag=jetson"; do
  # shellcheck disable=SC2086
  out="$(render --set inferenceMode=tensorrt $args)"
  assert_not_contains "tensorrt falls back to python ($args)" "$(inference_template "$out")" "INFERENCE_MODE"
  assert_not_contains "no mode annotation ($args)" "$out" "groundlight.dev/inference-mode"
done

# helm template skips NOTES.txt, and helm install --dry-run requires a cluster in Helm 3.
# Render NOTES.txt through helm template via a temporary wrapper template in a copy of the chart.
NOTES_TMP="$(mktemp -d)"
trap 'rm -rf "$NOTES_TMP"' EXIT
cp -R "$CHART" "$NOTES_TMP/chart"
{ echo '{{- define "__notes_test" -}}'; cat "$NOTES_TMP/chart/templates/NOTES.txt"; echo '{{- end -}}'; } > "$NOTES_TMP/chart/templates/_notes_test.tpl"
printf 'notes: |\n{{- include "__notes_test" . | nindent 2 }}\n' > "$NOTES_TMP/chart/templates/notes_test.yaml"

notes() {
  helm template test "$NOTES_TMP/chart" --show-only templates/notes_test.yaml \
    --set "groundlightApiToken=${TOKEN}" --set inferenceTag=abc123-main "$@"
}
out="$(notes --set inferenceMode=tensorrt)"
assert_contains "NOTES warn when tensorrt can't apply" "$out" 'inferenceMode is "tensorrt", but'
out="$(notes --set inferenceServer=triton --set inferenceMode=tensorrt)"
assert_not_contains "no NOTES warning when it applies" "$out" 'inferenceMode is "tensorrt", but'

assert_render_fails "unknown mode" 'inferenceMode must be "python" or "tensorrt"' --set inferenceMode=onnx

echo
echo "Passed: $pass  Failed: $fail"
if [[ "$fail" -ne 0 ]]; then
  exit 1
fi
echo "All inferenceMode render assertions passed."
