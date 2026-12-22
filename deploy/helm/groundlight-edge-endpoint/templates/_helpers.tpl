{{/*
Expand the name of the chart.
*/}}
{{- define "groundlight-edge-endpoint.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "groundlight-edge-endpoint.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "groundlight-edge-endpoint.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "groundlight-edge-endpoint.labels" -}}
helm.sh/chart: {{ include "groundlight-edge-endpoint.chart" . }}
{{ include "groundlight-edge-endpoint.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "groundlight-edge-endpoint.selectorLabels" -}}
app.kubernetes.io/name: {{ include "groundlight-edge-endpoint.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "groundlight-edge-endpoint.serviceAccountName" -}}
{{- if .Values.serviceAccount.create }}
{{- default (include "groundlight-edge-endpoint.fullname" .) .Values.serviceAccount.name }}
{{- else }}
{{- default "default" .Values.serviceAccount.name }}
{{- end }}
{{- end }}

{{/*
    We want to "own" the namespace we install into. This is a safety mechanism to ensure that
    can run the full lifecycle without getting tangled up with other stuff going on in the cluster.
*/}}
{{- define "validate.namespace" -}}
{{- $ns := lookup "v1" "Namespace" "" .Values.namespace }}
{{- if $ns }}
  {{- $helmOwner := index $ns.metadata.labels "app.kubernetes.io/managed-by" | default "" }}
  {{- $releaseName := index $ns.metadata.labels "app.kubernetes.io/instance" | default "" }}
  {{- if or (ne $helmOwner "Helm") (ne $releaseName .Release.Name) }}
    {{ fail (printf "❌ Error: Namespace '%s' already exists but is NOT owned by this Helm release ('%s'). Aborting deployment!" .Values.namespace .Release.Name) }}
  {{- end }}
{{- end }}
{{- end }}

{{/*
  Canonical origin (scheme://host) of upstreamEndpoint for edgeArtifactsMap lookup.
  Drops path, query, and trailing slash. Requires an absolute HTTPS URL, unless
  edgeArtifactsProfile names the edgeArtifactsMap origin to use instead. In that case
  upstreamEndpoint may be any absolute http(s) URL (e.g. an in-cluster service).
*/}}
{{- define "groundlight-edge-endpoint.upstreamOrigin" -}}
{{- if .Values.edgeArtifactsProfile -}}
{{- $profile := urlParse .Values.edgeArtifactsProfile -}}
{{- if or (ne (index $profile "scheme") "https") (not (index $profile "host")) -}}
{{- fail (printf "edgeArtifactsProfile %q must be an absolute HTTPS URL" .Values.edgeArtifactsProfile) -}}
{{- end -}}
{{- $upstream := urlParse .Values.upstreamEndpoint -}}
{{- if or (not (has (index $upstream "scheme") (list "http" "https"))) (not (index $upstream "host")) -}}
{{- fail (printf "upstreamEndpoint %q must be an absolute http or https URL" .Values.upstreamEndpoint) -}}
{{- end -}}
{{- printf "%s://%s" (index $profile "scheme") (index $profile "host") -}}
{{- else -}}
{{- $parsed := urlParse .Values.upstreamEndpoint -}}
{{- $scheme := index $parsed "scheme" -}}
{{- $host := index $parsed "host" -}}
{{- if or (ne $scheme "https") (not $host) -}}
{{- fail (printf "upstreamEndpoint %q must be an absolute HTTPS URL" .Values.upstreamEndpoint) -}}
{{- end -}}
{{- printf "%s://%s" $scheme $host -}}
{{- end -}}
{{- end -}}

{{/*
  edgeArtifactsMap entry for the canonical upstream origin, as JSON. Fails closed
  when the origin is absent from the map.
*/}}
{{- define "groundlight-edge-endpoint.edgeArtifacts" -}}
{{- $origin := include "groundlight-edge-endpoint.upstreamOrigin" . -}}
{{- if not (hasKey .Values.edgeArtifactsMap $origin) -}}
{{- fail (printf "The provided upstreamEndpoint %q is not a recognized Groundlight API URL. Verify the value and try again." .Values.upstreamEndpoint) -}}
{{- end -}}
{{- index .Values.edgeArtifactsMap $origin | toJson -}}
{{- end -}}

{{/*
  Default image tag: values.imageTag if set, otherwise edgeArtifactsMap for the
  upstream. edgeEndpointTag / inferenceTag override this per image.
*/}}
{{- define "groundlight-edge-endpoint.imageTag" -}}
{{- if .Values.imageTag -}}
{{- .Values.imageTag -}}
{{- else -}}
{{- (include "groundlight-edge-endpoint.edgeArtifacts" . | fromJson).imageTag -}}
{{- end -}}
{{- end -}}

{{/*
  Determine the correct image tag to use for each container type. If the specific
  override is set for that image, use it. Otherwise, use the resolved imageTag.
*/}}
{{- define "groundlight-edge-endpoint.edgeEndpointTag" -}}
{{- .Values.edgeEndpointTag | default (include "groundlight-edge-endpoint.imageTag" .) }}
{{- end }}

{{- define "groundlight-edge-endpoint.inferenceTag" -}}
{{- .Values.inferenceTag | default (include "groundlight-edge-endpoint.imageTag" .) }}
{{- end }}

{{/*
  Resolve the edge image base (ECR registry host plus optional repo prefix) for the
  configured upstreamEndpoint via edgeArtifactsMap. An explicit .Values.ecrRegistry
  overrides the map. Unknown upstreams fail at render time (see edgeArtifacts).
  The result is prepended to each image repo name, so it never ends with a slash.
*/}}
{{- define "groundlight-edge-endpoint.ecrRegistry" -}}
{{- if .Values.ecrRegistry -}}
{{- .Values.ecrRegistry -}}
{{- else -}}
{{- (include "groundlight-edge-endpoint.edgeArtifacts" . | fromJson).ecrRegistry -}}
{{- end -}}
{{- end -}}

{{/*
  The registry host portion of the resolved image base (everything before the first
  "/"). Image pull secrets key on the registry host, so the registry-credentials
  docker-server must use this rather than the full image base.
*/}}
{{- define "groundlight-edge-endpoint.ecrRegistryHost" -}}
{{- include "groundlight-edge-endpoint.ecrRegistry" . | splitList "/" | first -}}
{{- end -}}

{{/*
  AWS region for the ECR login, derived from the resolved registry host
  (<acct>.dkr.ecr[-fips].<region>.amazonaws.com). An ECR authorization token is
  region-scoped: a token minted in one region is rejected with 400 Bad Request by a
  registry in another, so this must track ecrRegistry rather than the chart-wide
  awsRegion. Falls back to .Values.awsRegion when ecrRegistry has been overridden to
  something that is not an ECR host, so that escape hatch keeps working.
*/}}
{{- define "groundlight-edge-endpoint.ecrRegion" -}}
{{- $host := include "groundlight-edge-endpoint.ecrRegistryHost" . -}}
{{- $p := splitList "." $host -}}
{{- if and (eq (len $p) 6) (eq (index $p 1) "dkr") (hasPrefix "ecr" (index $p 2)) (eq (index $p 4) "amazonaws") (eq (index $p 5) "com") -}}
{{- index $p 3 -}}
{{- else -}}
{{- .Values.awsRegion -}}
{{- end -}}
{{- end -}}

{{/*
  Resolve the S3 bucket for model-weight mounts from edgeArtifactsMap, unless
  s3Mount.bucket is set as an explicit override.
*/}}
{{- define "groundlight-edge-endpoint.s3Bucket" -}}
{{- if .Values.s3Mount.bucket -}}
{{- .Values.s3Mount.bucket -}}
{{- else -}}
{{- (include "groundlight-edge-endpoint.edgeArtifacts" . | fromJson).s3Bucket -}}
{{- end -}}
{{- end -}}

{{/*
  Resolve the S3 region for model-weight mounts from edgeArtifactsMap, unless
  s3Mount.region is set as an explicit override.
*/}}
{{- define "groundlight-edge-endpoint.s3Region" -}}
{{- if .Values.s3Mount.region -}}
{{- .Values.s3Mount.region -}}
{{- else -}}
{{- (include "groundlight-edge-endpoint.edgeArtifacts" . | fromJson).s3Region -}}
{{- end -}}
{{- end -}}

{{/*
  Cron schedule for the refresh-ecr-creds job, derived from edgeArtifactsMap so
  environments with shorter credential TTLs (edge-artifacts AssumeRole, 1h) can
  refresh more often without changing the cadence for legacy GL_Public installs.
*/}}
{{- define "groundlight-edge-endpoint.credentialRefreshSchedule" -}}
{{- (include "groundlight-edge-endpoint.edgeArtifacts" . | fromJson).credentialRefreshSchedule -}}
{{- end -}}

{{/*
  Determine the correct pull policy to use for each container type. If it is 
  a dev tag, we use "Never" to avoid pulling from the registry. Otherwise,
  we use the global pull policy.
*/}}
{{- define "groundlight-edge-endpoint.edgeEndpointPullPolicy" -}}
{{- $tag := include "groundlight-edge-endpoint.edgeEndpointTag" . -}}
{{- if eq $tag "dev" -}}
Never
{{- else -}}
{{- default "IfNotPresent" .Values.imagePullPolicy -}}
{{- end -}}
{{- end -}}

{{- define "groundlight-edge-endpoint.inferencePullPolicy" -}}
{{- $tag := include "groundlight-edge-endpoint.inferenceTag" . -}}
{{- if eq $tag "dev" -}}
Never
{{- else -}}
{{- default "IfNotPresent" .Values.imagePullPolicy -}}
{{- end -}}
{{- end -}}

{{/*
  Get the edge config. If the user supplies one via `--set-file configFile=...yaml`,
  use that. Otherwise, fall back to an empty config; the EdgeEndpointConfig pydantic
  model in the python-sdk provides all defaults. This helper is also used as a nonce
  to restart the pod when the config changes.
*/}}
{{- define "groundlight-edge-endpoint.edgeConfig" -}}
{{- if .Values.configFile }}
{{- .Values.configFile }}
{{- else }}
{}
{{- end }}
{{- end }}

{{/*
  Validate that edge-config.yaml is parseable YAML at template-render time.
  Structural/semantic validation is handled by the Pydantic models at app startup.
*/}}
{{- define "validate.edgeConfig" -}}
{{- $raw := include "groundlight-edge-endpoint.edgeConfig" . -}}
{{- $parsed := fromYaml $raw -}}
{{- if and (kindIs "map" $parsed) (hasKey $parsed "Error") (eq (len $parsed) 1) (hasPrefix "error converting YAML to JSON:" (toString (index $parsed "Error"))) -}}
  {{- fail (printf "edge-config.yaml contains invalid YAML:\n%s" (index $parsed "Error")) -}}
{{- end -}}
{{- end -}}

{{/*
  Validate that models are provided when s3Mount is disabled.
*/}}
{{- define "validate.modelsVolume" -}}
{{- $s3Enabled := true -}}
{{- if hasKey .Values "s3Mount" -}}
  {{- if hasKey .Values.s3Mount "enabled" -}}
    {{- $s3Enabled = .Values.s3Mount.enabled -}}
  {{- end -}}
{{- end -}}
{{- $hasModelsVol := false -}}
{{- if hasKey .Values "inferenceDeployment" -}}
  {{- if hasKey .Values.inferenceDeployment "modelsVolume" -}}
    {{- $hasModelsVol = not (empty .Values.inferenceDeployment.modelsVolume) -}}
  {{- end -}}
{{- end -}}
{{- if and (not $s3Enabled) (not $hasModelsVol) -}}
  {{- fail "When s3Mount.enabled is false, inferenceDeployment.modelsVolume must be specified to provide /opt/models." -}}
{{- end -}}
{{- end -}}

{{/*
  Helper to check if a feature flag or map value is enabled, defaulting to true if unset.
*/}}
{{- define "groundlight.valueOrDefaultTrue" -}}
{{- $val := index . 0 -}}
{{- if kindIs "invalid" $val -}}
true
{{- else if kindIs "bool" $val -}}
{{- $val -}}
{{- else -}}
true
{{- end -}}
{{- end -}}

{{/*
  Validate that the model-updater's rollout-ready timeout stays strictly under the
  inference pod's startupProbe ceiling (failureThreshold * 10s). If it doesn't,
  kubelet can kill the inference pod for a failed startup probe while the
  model-updater is still polling for it to become Ready  -  pods can effectively
  never start up. Catch the misconfiguration at `helm install/upgrade` rather
  than 45 min later when pods start crash-looping.
*/}}
{{- define "validate.timeouts" -}}
{{- $rollout := int .Values.modelUpdater.rolloutReadyTimeoutSeconds -}}
{{- $ceiling := mul (int .Values.inferenceDeployment.startupProbe.failureThreshold) 10 -}}
{{- if ge $rollout $ceiling -}}
  {{- fail (printf "modelUpdater.rolloutReadyTimeoutSeconds (%ds) must be less than inferenceDeployment.startupProbe.failureThreshold × 10s (%ds). Raise inferenceDeployment.startupProbe.failureThreshold proportionally when increasing modelUpdater.rolloutReadyTimeoutSeconds." $rollout $ceiling) -}}
{{- end -}}
{{- end -}}

{{/*
  Same busybox as apply-edge-config. FIPS app images are distroless and have
  no chown; do not pull a second image (aws-cli) just for this init.
*/}}
{{- define "groundlight-edge-endpoint.hostPathChown.image" -}}
busybox:1.36
{{- end -}}

{{/*
  Root init container that chowns Edge-owned writable mounts to uid 65532.

  FIPS images run as USER 65532. kubelet creates hostPath DirectoryOrCreate as
  root, and fsGroup does not chown hostPath. The PVC (edge-endpoint-pvc) is
  included too so a local-path volume that happened to be root-owned still
  works; fsGroup would usually cover that case. The chart does not set a
  global runAsUser: FIPS-ness is the image USER plus which registry the
  device pulls.

  Caller passes a list of dicts with name, mountPath, and optional chownPath
  (defaults to mountPath). Optional exclude is a space-separated list of
  immediate child names to leave alone (pinamod FUSE dirs on the shared PVC).
  Chown the whole device hostPath: tokens, edge-metrics, and edge-profiling
  are all written by USER 65532. certs are also a separate nginx-certs volume.
  When exclude is set, also chown the mount root itself (not recursive) so
  USER 65532 can create siblings of the excluded dirs.
*/}}
{{- define "groundlight-edge-endpoint.chownHostPaths.initContainer" -}}
- name: chown-hostpaths
  image: {{ include "groundlight-edge-endpoint.hostPathChown.image" . }}
  imagePullPolicy: IfNotPresent
  securityContext:
    runAsUser: 0
  command:
    - /bin/sh
    - -ec
    - mkdir -p{{ range . }} {{ .chownPath | default .mountPath }}{{ end }}; {{ range . }}{{ if .exclude }}chown 65532:65532 {{ .mountPath }}; find {{ .mountPath }} -mindepth 1 -maxdepth 1{{ range (splitList " " .exclude) }} ! -name {{ . | quote }}{{ end }} -exec chown -R 65532:65532 {} +; {{ else }}chown -R 65532:65532 {{ .chownPath | default .mountPath }}; {{ end }}{{ end }}
  volumeMounts:
  {{- range . }}
    - name: {{ .name }}
      mountPath: {{ .mountPath }}
  {{- end }}
{{- end -}}


{{/*
  Settings for the server inference pods run (values.inferenceServer), as JSON. Triton
  images are published as the FastAPI image's tag plus "-triton", for x86_64 only, and
  there is no minimal or Jetson Triton image. Other arm64 devices can't be detected at
  render time. A missing value means "fastapi": `helm upgrade --reuse-values` from a chart
  that predates the setting keeps the old values without this chart's defaults.
*/}}
{{- define "groundlight-edge-endpoint.inferenceServer" -}}
{{- $name := .Values.inferenceServer | default "fastapi" -}}
{{- $servers := dict
  "fastapi" (dict "name" "fastapi" "imageTagSuffix" "" "livePath" "/health/live" "readyPath" "/health/ready")
  "triton" (dict "name" "triton" "imageTagSuffix" "-triton" "livePath" "/v2/health/live" "readyPath" "/v2/health/ready")
-}}
{{- if not (hasKey $servers (toString $name)) -}}
  {{- fail (printf "inferenceServer must be \"fastapi\" or \"triton\", got %q" (toString $name)) -}}
{{- end -}}
{{- if and (eq $name "triton") .Values.useMinimalImage -}}
  {{- fail "inferenceServer \"triton\" has no minimal image; set useMinimalImage=false" -}}
{{- end -}}
{{- if and (eq $name "triton") (eq (include "groundlight-edge-endpoint.inferenceTag" .) "jetson") -}}
  {{- fail "inferenceServer \"triton\" has no Jetson image; keep Jetson devices on inferenceServer=fastapi" -}}
{{- end -}}
{{- get $servers $name | toJson -}}
{{- end -}}


{{/*
  The inference mode Triton pods actually get, from values.inferenceMode: "tensorrt" only for Triton pods on
  GPU devices, otherwise "python". Triton already refuses to render for Jetson (see inferenceServer). An
  unset value (a `--reuse-values` upgrade from a chart without inferenceMode) means "python".
*/}}
{{- define "groundlight-edge-endpoint.inferenceMode" -}}
{{- $requested := .Values.inferenceMode | default "python" -}}
{{- if not (has $requested (list "python" "tensorrt")) -}}
  {{- fail (printf "inferenceMode must be \"python\" or \"tensorrt\", got %q" (toString $requested)) -}}
{{- end -}}
{{- $server := include "groundlight-edge-endpoint.inferenceServer" . | fromJson -}}
{{- if and (eq $requested "tensorrt") (eq $server.name "triton") (eq .Values.inferenceFlavor "gpu") -}}
tensorrt
{{- else -}}
python
{{- end -}}
{{- end -}}

{{/*
  An integer chart value as a decimal string, or a failed render naming the value. Takes (list name value
  minimum). Numbers from values.yaml arrive as float64 and numbers from --set as int64; digit strings (from
  --set-string or quoted YAML) are accepted too. Fractions, booleans, values below minimum and values above
  999999999 fail. The nine-digit cap is checked before atoi, which returns 0 on overflow.
*/}}
{{- define "groundlight-edge-endpoint.intValue" -}}
{{- $name := index . 0 -}}
{{- $value := index . 1 -}}
{{- $minimum := index . 2 -}}
{{- $text := "" -}}
{{- if kindIs "float64" $value -}}
  {{- if eq $value (float64 (int64 $value)) -}}
    {{- $text = toString (int64 $value) -}}
  {{- end -}}
{{- else if or (kindIs "int" $value) (kindIs "int64" $value) (kindIs "string" $value) -}}
  {{- $text = toString $value -}}
{{- end -}}
{{- if or (not (regexMatch "^[0-9]{1,9}$" $text)) (lt (atoi $text) $minimum) -}}
  {{- fail (printf "%s must be an integer from %d to 999999999, got %s" $name $minimum (toJson $value)) -}}
{{- end -}}
{{- atoi $text | toString -}}
{{- end -}}

{{/*
  TensorRT-mode tuning for inference pods, as JSON: "set" lists the tensorrt.* values that are set, and "env"
  holds their GL_TENSORRT_* env vars, only when the resolved inferenceMode is "tensorrt". Set values are
  validated in either mode. A missing tensorrt block (a `--reuse-values` upgrade from a chart without it)
  sets nothing.
*/}}
{{- define "groundlight-edge-endpoint.tensorrtPodSettings" -}}
{{- $values := .Values.tensorrt | default dict -}}
{{- $set := list -}}
{{- $env := list -}}
{{- if not (kindIs "invalid" $values.postDevice) -}}
  {{- if not (has $values.postDevice (list "cpu" "cuda")) -}}
    {{- fail (printf "tensorrt.postDevice must be \"cpu\" or \"cuda\", got %s" (toJson $values.postDevice)) -}}
  {{- end -}}
  {{- $set = append $set "postDevice" -}}
  {{- $env = append $env (dict "name" "GL_TENSORRT_POST_DEVICE" "value" $values.postDevice) -}}
{{- end -}}
{{- range list
  (list "postInstances" "GL_TENSORRT_POST_INSTANCES" 1)
  (list "postThreads" "GL_TENSORRT_POST_THREADS" 1)
  (list "engineQueueDelayUs" "GL_TENSORRT_ENGINE_QUEUE_DELAY_US" 0)
  (list "postQueueDelayUs" "GL_TENSORRT_POST_QUEUE_DELAY_US" 0)
-}}
  {{- $key := index . 0 -}}
  {{- $value := index $values $key -}}
  {{- if not (kindIs "invalid" $value) -}}
    {{- $number := include "groundlight-edge-endpoint.intValue" (list (printf "tensorrt.%s" $key) $value (index . 2)) -}}
    {{- $set = append $set $key -}}
    {{- $env = append $env (dict "name" (index . 1) "value" $number) -}}
  {{- end -}}
{{- end -}}
{{- if ne (include "groundlight-edge-endpoint.inferenceMode" .) "tensorrt" -}}
  {{- $env = list -}}
{{- end -}}
{{- dict "set" $set "env" $env | toJson -}}
{{- end -}}

{{/*
  The model updater's engine request settings, as JSON: "env" holds GL_TENSORRT_ENGINE_* for the batch profile and,
  when set, the precision, only when the resolved inferenceMode is "tensorrt". The values are validated in either
  mode. Missing values (a `--reuse-values` upgrade from a chart without them) mean the chart defaults.
*/}}
{{- define "groundlight-edge-endpoint.tensorrtEngineRequestSettings" -}}
{{- $values := .Values.tensorrt | default dict -}}
{{- $batch := index $values "engineBatch" | default dict -}}
{{- $opt := index $batch "opt" -}}
{{- if kindIs "invalid" $opt -}}{{- $opt = 4 -}}{{- end -}}
{{- $max := index $batch "max" -}}
{{- if kindIs "invalid" $max -}}{{- $max = 8 -}}{{- end -}}
{{- $optText := include "groundlight-edge-endpoint.intValue" (list "tensorrt.engineBatch.opt" $opt 1) -}}
{{- $maxText := include "groundlight-edge-endpoint.intValue" (list "tensorrt.engineBatch.max" $max 1) -}}
{{- if or (gt (atoi $optText) (atoi $maxText)) (gt (atoi $maxText) 256) -}}
  {{- fail (printf "tensorrt.engineBatch must satisfy 1 <= opt <= max <= 256, got opt=%s max=%s" $optText $maxText) -}}
{{- end -}}
{{- $env := list
  (dict "name" "GL_TENSORRT_ENGINE_OPT_BATCH_SIZE" "value" $optText)
  (dict "name" "GL_TENSORRT_ENGINE_MAX_BATCH_SIZE" "value" $maxText)
-}}
{{- $precision := index $values "enginePrecision" -}}
{{- if not (kindIs "invalid" $precision) -}}
  {{- if not (has $precision (list "fp16" "fp32")) -}}
    {{- fail (printf "tensorrt.enginePrecision must be \"fp16\", \"fp32\" or null, got %s" (toJson $precision)) -}}
  {{- end -}}
  {{- $env = append $env (dict "name" "GL_TENSORRT_ENGINE_PRECISION" "value" $precision) -}}
{{- end -}}
{{- if ne (include "groundlight-edge-endpoint.inferenceMode" .) "tensorrt" -}}
  {{- $env = list -}}
{{- end -}}
{{- dict "env" $env | toJson -}}
{{- end -}}

{{/*
  The GPU sharing inference pods actually get, from values.gpuSharing: "mps" only for Triton pods on
  GPU devices, otherwise "none". Triton already refuses to render for Jetson (see inferenceServer). An
  unset value (a `--reuse-values` upgrade from a chart without gpuSharing) means "none".
*/}}
{{- define "groundlight-edge-endpoint.gpuSharing" -}}
{{- $requested := .Values.gpuSharing | default "none" -}}
{{- if not (has $requested (list "none" "mps")) -}}
  {{- fail (printf "gpuSharing must be \"none\" or \"mps\", got %q" $requested) -}}
{{- end -}}
{{- $server := include "groundlight-edge-endpoint.inferenceServer" . | fromJson -}}
{{- if and (eq $requested "mps") (eq $server.name "triton") (eq .Values.inferenceFlavor "gpu") -}}
mps
{{- else -}}
none
{{- end -}}
{{- end -}}

{{/*
  The MPS daemon's pipe directory on the host, shared by the daemon and every Triton pod that joins MPS.
*/}}
{{- define "groundlight-edge-endpoint.mpsPipeDirectory" -}}
{{- if not .Values.mps -}}
  {{- fail "gpuSharing \"mps\" needs the chart's mps values, which a --reuse-values upgrade from an older chart drops; use --reset-then-reuse-values" -}}
{{- end -}}
{{- printf "%s/pipe" (trimSuffix "/" .Values.mps.hostDirectory) -}}
{{- end -}}

{{/*
  Inference pod settings for the resolved GPU sharing, as JSON: extra env vars, volume mounts and volumes.
*/}}
{{- define "groundlight-edge-endpoint.gpuSharingPodSettings" -}}
{{- if eq (include "groundlight-edge-endpoint.gpuSharing" .) "mps" -}}
{{- $pipe := include "groundlight-edge-endpoint.mpsPipeDirectory" . -}}
{{- dict
  "env" (list
    (dict "name" "CUDA_MPS_PIPE_DIRECTORY" "value" $pipe)
    (dict "name" "GL_MPS_MAX_CLIENTS_PER_GPU" "value" (toString .Values.mps.maxClientsPerGpu)))
  "volumeMounts" (list (dict "name" "mps-pipe" "mountPath" $pipe))
  "volumes" (list (dict "name" "mps-pipe" "hostPath" (dict "path" $pipe "type" "DirectoryOrCreate")))
  | toJson -}}
{{- else -}}
{{- dict "env" (list) "volumeMounts" (list) "volumes" (list) | toJson -}}
{{- end -}}
{{- end -}}

{{/*
  How inference pods choose their GPUs: "ledger" for Triton pods on GPU devices, which record their placement in
  a node-wide ledger so that pods starting together spread across GPUs, otherwise "none". It applies with or
  without MPS. Triton already refuses to render for Jetson (see inferenceServer). The ledger is a hostPath, and
  it identifies each pod by its tritonserver's host PID, so it also needs hostPathVolumes and
  inferenceDeployment.hostPID. An unset value counts as on, as elsewhere in the chart.
*/}}
{{- define "groundlight-edge-endpoint.gpuPlacement" -}}
{{- $server := include "groundlight-edge-endpoint.inferenceServer" . | fromJson -}}
{{- $hostPathVolumes := hasKey .Values "hostPathVolumes" | ternary .Values.hostPathVolumes true -}}
{{- $hostPID := hasKey .Values.inferenceDeployment "hostPID" | ternary .Values.inferenceDeployment.hostPID true -}}
{{- if and (eq $server.name "triton") (eq .Values.inferenceFlavor "gpu") $hostPathVolumes $hostPID -}}
ledger
{{- else -}}
none
{{- end -}}
{{- end -}}

{{/*
  Inference pod settings for the resolved GPU placement, as JSON: extra env vars, volume mounts and volumes. The
  ledger directory is on /run, which is tmpfs, so the ledger empties whenever the node's pods all stop.
*/}}
{{- define "groundlight-edge-endpoint.gpuPlacementPodSettings" -}}
{{- if eq (include "groundlight-edge-endpoint.gpuPlacement" .) "ledger" -}}
{{- $directory := "/run/groundlight/gpu-placement" -}}
{{- dict
  "env" (list (dict "name" "GL_GPU_PLACEMENT_DIRECTORY" "value" $directory))
  "volumeMounts" (list (dict "name" "gpu-placement" "mountPath" $directory))
  "volumes" (list (dict "name" "gpu-placement" "hostPath" (dict "path" $directory "type" "DirectoryOrCreate")))
  | toJson -}}
{{- else -}}
{{- dict "env" (list) "volumeMounts" (list) "volumes" (list) | toJson -}}
{{- end -}}
{{- end -}}
