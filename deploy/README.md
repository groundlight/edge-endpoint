# Setting up the Edge Endpoint

The edge endpoint runs under Kubernetes, typically on a single-node cluster, which could be just a raspberry pi, or a powerful GPU server.  If you have a lot of detectors, it will scale out to a large multi-node cluster as well with zero changes except to the Kubernetes cluster setup. 

The instructions below are fairly opinionated, optimized for single-node cluster setup, using k3s, on an Ubuntu/Debian-based system.  If you want to set it up with a different flavor of kubernetes, that should work. Take the instructions below as a starting point and adjust as needed.

## Instructions for setting up a single-node Edge Endpoint

These are the steps to set up a single-node Edge Endpoint:

1. [Set up a local Kubernetes cluster with k3s](#setting-up-single-node-kubernetes-with-k3s).
2. [Set your Groundlight API token](#set-the-groundlight-api-token).
3. [Set up to use the Helm package manager](#setting-up-for-helm).
4. [Install the Edge Endpoint with Helm](#installing-the-edge-endpoint-with-helm).
5. [Confirm that the Edge Endpoint is running](#verifying-the-installation).

If you follow these instructions and something isn't working, please check the [troubleshooting section](#troubleshooting-deployments) for help.

### TL;DR - No fluff, just bash commands

This is the quick version of the instructions above.  On a fresh system with no other customization, you can run the following commands to set up the Edge Endpoint.

Before starting, get a Groundlight API token from the Groundlight web app and set it as an environment variable:

```shell
export GROUNDLIGHT_API_TOKEN="api_xxxxxx"
```

Then, run the following commands to set up the Edge Endpoint:

For GPU-based systems:

```shell
curl -fsSL https://raw.githubusercontent.com/groundlight/edge-endpoint/refs/heads/main/deploy/bin/install-k3s.sh | bash -s gpu
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
helm upgrade -i -n default edge-endpoint edge-endpoint/groundlight-edge-endpoint \
  --set groundlightApiToken="${GROUNDLIGHT_API_TOKEN}"
```

For CPU-based systems:

```shell
curl -fsSL https://raw.githubusercontent.com/groundlight/edge-endpoint/refs/heads/main/deploy/bin/install-k3s.sh | bash -s cpu
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
helm upgrade -i -n default edge-endpoint edge-endpoint/groundlight-edge-endpoint \
  --set groundlightApiToken="${GROUNDLIGHT_API_TOKEN}" \
  --set inferenceFlavor=cpu
```

For Jetson Orin-based systems (experimental):

```shell
curl -fsSL https://raw.githubusercontent.com/groundlight/edge-endpoint/refs/heads/main/deploy/bin/install-k3s.sh | bash -s jetson
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
helm upgrade -i -n default edge-endpoint edge-endpoint/groundlight-edge-endpoint \
  --set groundlightApiToken="${GROUNDLIGHT_API_TOKEN}" \
  --set inferenceTag="jetson"
```

You're done. You can skip down to [Verifying the Installation](#verifying-the-installation) to confirm that the Edge Endpoint is running.

### Setting up Single-Node Kubernetes with k3s

If you don't have [k3s](https://docs.k3s.io/) installed, there is a script which can install it depending on whether you have a NVidia GPU or not.  If you don't set up a GPU, the models will run on the CPU, but be somewhat slower.

```shell
# For GPU inference
curl -fsSL -O https://raw.githubusercontent.com/groundlight/edge-endpoint/refs/heads/main/deploy/bin/install-k3s.sh 
bash ./install-k3s.sh gpu
```

```shell
# For CPU inference
curl -fsSL -O https://raw.githubusercontent.com/groundlight/edge-endpoint/refs/heads/main/deploy/bin/install-k3s.sh 
bash ./install-k3s.sh cpu
```

This script will install the k3s Kubernetes distribution on your machine.  If you use the `gpu` argument, the script will also install the  NVIDIA GPU plugin for Kubernetes. It will also install the [Helm](https://helm.sh) package manager, which is used to deploy the edge-endpoint, and the Linux utilities `curl` and `jq`, if you don't already have them.

### Set the Groundlight API Token

To enable the Edge Endpoint to communicate with the Groundlight service, you need to get a
Groundlight API token. You can create one on [this page](https://dashboard.groundlight.ai/reef/my-account/api-tokens) and set it as an environment variable.

```shell
export GROUNDLIGHT_API_TOKEN="api_xxxxxx"
```

> [!NOTE]
> Your Groundlight account needs to be enabled to support the Edge Endpoint. If you don't have 
> access to the Edge Endpoint, please contact Groundlight support (axon-vision-support@axon.com).

### Setting up for Helm

[Helm](https://helm.sh/) is a package manager for Kubernetes. Groundlight distributes the edge endpoint via a "Helm Chart."

If you've just installed k3s with the setup script above, you should have Helm installed and the edge-endpoint chart repository added. In this case, you can skip to step 3.  

If you're setting up Helm on a machine that already has k3s (or another Kubernetes environment) installed, do all three steps to get started.

####  Step 1: Install Helm

Run the Helm install script (as described [here](https://helm.sh/docs/intro/install/)):

```shell
curl -fsSL -o /tmp/get_helm.sh https://raw.githubusercontent.com/helm/helm/master/scripts/get-helm-3
bash /tmp/get_helm.sh
```


#### Step 2: Add the Groundlight Helm repository
```
helm repo add edge-endpoint https://code.groundlight.ai/edge-endpoint/
helm repo update
```

#### Step 3: Point Helm to the k3s cluster

If you installed k3s with the script above, it should have created a kubeconfig file in `/etc/rancher/k3s/k3s.yaml`.  This is the file that Helm will use to connect to your k3s cluster.

If you're running with k3s and you haven't created a kubeconfig file in your home directory, you need to tell Helm to use the one that k3s created.  You can do this by setting the `KUBECONFIG` environment variable:

```shell 
export KUBECONFIG=/etc/rancher/k3s/k3s.yaml
```

You probably want to set this in your `.bashrc` or `.zshrc` file so you don't have to set it every time you open a new terminal.


### Installing the Edge Endpoint with Helm

For a simple, default installation, you can run the following command:

```shell
helm upgrade -i -n default edge-endpoint edge-endpoint/groundlight-edge-endpoint \
  --set groundlightApiToken="${GROUNDLIGHT_API_TOKEN}"
```

This will install the Edge Endpoint doing GPU-based inference in the `edge` namespace in your k3s cluster and expose it via HTTPS on port 30143 on your local node. Helm will keep a history of the installation in the `default` namespace (signified by the `-n default` flag).

To change values that you've customized after you've installed the Edge Endpoint or to install an updated chart, use the `helm upgrade` command. For example, to change the `groundlightApiToken` value, you can run:

```shell
helm upgrade -i -n default edge-endpoint edge-endpoint/groundlight-edge-endpoint \
  --set groundlightApiToken="<new groundlight api token>"
```

#### Variation: Custom Edge Endpoint Configuration

You might want to customize the edge config file to include the detector ID's you want to run. See [the guide to configuring detectors](/CONFIGURING-DETECTORS.md) for more information. Adding detector ID's to the config file will cause inference pods to be initialized automatically for each detector and provides you finer-grained control over each detector's behavior. By default, image queries for a detector that is not in the config are rejected. Set `requireConfiguredDetectors` to `false` to accept those queries, start an inference pod for the detector, and send the image to the cloud until the pod is ready.

You can find an example edge config file here: [edge-config.yaml](https://github.com/groundlight/edge-endpoint/blob/clone-free-install/configs/edge-config.yaml). The easiest path is to download that file and modify it to your needs.

To use a custom edge config file, set the `configFile` Helm value to the path of the file:

```shell
helm upgrade -i -n default edge-endpoint edge-endpoint/groundlight-edge-endpoint \
  --set groundlightApiToken="${GROUNDLIGHT_API_TOKEN}" --set-file configFile=/path/to/your/edge-config.yaml
```
#### Variation: CPU Mode Inference

If the system you're running on doesn't have a GPU, you can run the Edge Endpoint in CPU mode. To do this, set the `inferenceFlavor` Helm value to `cpu`:

```shell
helm upgrade -i -n default edge-endpoint edge-endpoint/groundlight-edge-endpoint \
  --set groundlightApiToken="${GROUNDLIGHT_API_TOKEN}" \
  --set inferenceFlavor=cpu
```

#### Variation: Enable HTTP

By default, the Edge Endpoint only serves HTTPS (with a self-signed certificate) on port 30143. Unencrypted HTTP on port 30101 is disabled by default. If you need HTTP access (for example, for local development or clients that can't handle the self-signed certificate), set `httpEnabled=true`:

```shell
helm upgrade -i -n default edge-endpoint edge-endpoint/groundlight-edge-endpoint \
  --set groundlightApiToken="${GROUNDLIGHT_API_TOKEN}" \
  --set httpEnabled=true
```

#### Variation: Disable the network healer

The chart includes a small "network healer" deployment that restarts k3s when cluster DNS (CoreDNS) is unhealthy. This is most useful on devices where the host IP can change (for example laptops moving between networks), which can leave CoreDNS broken until k3s is restarted. It is enabled by default.

To disable it, set `networkHealer.enabled=false`:

```shell
helm upgrade -i -n default edge-endpoint edge-endpoint/groundlight-edge-endpoint \
  --set groundlightApiToken="${GROUNDLIGHT_API_TOKEN}" \
  --set networkHealer.enabled=false
```

#### Variation: Further Customization

The Helm chart supports various configuration options which can be set using `--set` flags. For the full list, with default values and documentation, see the [values.yaml](helm/groundlight-edge-endpoint/values.yaml) file.

If you want to customize a number of values, you can create a `values.yaml` file with your custom values and pass it to Helm:

```shell
helm upgrade -i -n default edge-endpoint edge-endpoint/groundlight-edge-endpoint -f /path/to/your/values.yaml
```

### Verifying the Installation

After installation, verify your pods are running:

```bash
kubectl get pods -n edge
```

You should see output similar to:

```
NAME                             READY   STATUS    RESTARTS   AGE
edge-endpoint-6d7b9c4b59-wdp8f   2/2     Running   0          2m
```

Now you can access the Edge Endpoint at `https://localhost:30143` (it uses a self-signed TLS certificate, so set `DISABLE_TLS_VERIFY=1` or pass `disable_tls_verification=True` to the `Groundlight()` constructor). For use with the Groundlight SDK, you can set the `GROUNDLIGHT_ENDPOINT` environment variable to `https://localhost:30143`.

### Uninstalling Edge Endpoint

To remove the Edge Endpoint deployed with Helm:

```bash
helm uninstall -n default edge-endpoint
```

## Troubleshooting Deployments

Here are some common issues you might encounter when deploying the edge endpoint and how to resolve them. If you have an issue that's not listed here, please contact Groundlight support at [axon-vision-support@axon.com](mailto:axon-vision-support@axon.com) for more assistence.

### Helm deployment fails with `validate-api-token` error

If you see an error like this when running the Helm install command:
```
Error: failed pre-install: 1 error occurred:
        * job validate-api-token-edge failed: BackoffLimitExceeded
```
it means that the API token you provided is not giving access.

There are two possible reasons for this:
1. The API token is invalid. Check the value you're providing and make sure it maps to a valid API token in the Groundlight web app.
2. Your account does not have permission to use edge services. Not all plans enable edge inference. To find out more and get your account enabled, contact Groundlight support at [axon-vision-support@axon.com](mailto:axon-vision-support@axon.com).

To diagnose which of these is the issue (or if it's something else entirely), you can check the logs of the `validate-api-token-edge` job:

```shell
kubectl logs -n default job/validate-api-token-edge
```

(If you're installing into a different namespace, replace `edge` in the job name with the name of your namespace.)

This will show you the error returned by the Groundlight cloud service.

After resolving this issue, you need to reset the Helm release to get back to a clean state. You can do this by running:

```shell
helm uninstall -n default edge-endpoint --keep-history
```

Then, re-run the Helm install command.

### Helm deployment fails with `namespaces "edge" not found`.

This happens when there was an initial failure in the Helm install command and the namespace was not created. 

To fix this, reset the Helm release to get back to a clean state. You can do this by running:

```shell
helm uninstall -n default edge-endpoint --keep-history
```

Then, re-run the Helm install command.

### Pods with `ImagePullBackOff` Status

Image pulls use short-lived ECR credentials refreshed by the `refresh-ecr-creds`
CronJob (created by the Helm chart). Check recent runs:

```shell
kubectl get cronjob -n edge refresh-ecr-creds
kubectl logs -n edge -l app=refresh-ecr-creds --tail=100
```

If the job is failing, the Groundlight API token is often invalid or not authorized
to fetch reader credentials, or the upstream endpoint is unreachable. Confirm the
`groundlight-api-token` secret and that pods can reach `upstreamEndpoint`.

### Changing IP Address Causes DNS Failures and Other Problems

When the host IP changes, k3s DNS (CoreDNS) can break until the cluster is restarted.
The Helm chart enables a network healer by default that detects this and restarts k3s;
see [Disable the network healer](#variation-disable-the-network-healer) if you need to
turn that off. On a laptop or other device that moves between networks, leave it enabled.

### EC2 Networking Setup Creates a Rule That Causes DNS Failures and Other Problems

Another source of DNS/Kubernetes service problems is the netplan setup that some EC2 nodes use. I don't know why this
happens on some nodes but not others, but it's easy to see if this is the problem. 

To check, run `ip rule`. If the output has an item with rule 1000 like the following, you have this issue:
```
0:      from 10.45.0.177 lookup 1000
```

to resolve this, simply run the script `deploy/bin/fix-g4-routing.sh`.

The issue should be permanently resolved at this point. You shouldn't need to run the script again on that node, 
even after rebooting.
## Building custom images

### Local development (edge-endpoint)

Build into the local k3s cluster with the fixed `dev` tag (no ECR push):

```shell
./deploy/bin/build-local-edge-endpoint-image.sh
```

FIPS (`Dockerfile.fips`, linux/amd64). Same `dev` tag and Helm values. Docker must be able to pull `cgr.dev/axon.com` first (`deploy/bin/ensure-chainguard-auth.sh`):

- Laptop: `chainctl auth login --org-name axon.com` then `chainctl auth configure-docker`.
- Headless: on a machine with a browser, `chainctl auth pull-token create --parent 644ce05dcfa4a1ac9e410de97e5b0d7f3194c656 --ttl=2h -o json`. On the build host, remove any `credHelpers["cgr.dev"]` from `~/.docker/config.json`, then `docker login cgr.dev` with that `identity_id` / `token`. Do not set `CI=true` to skip auth.

```shell
./deploy/bin/build-local-edge-endpoint-image-fips.sh
```

That defaults to the Axon-dev image name (`216731772508.../edge/edge-endpoint:dev`). For GL_Public naming:

```shell
ECR_ACCOUNT=767397850842 EDGE_ENDPOINT_IMAGE=edge-endpoint \
  ./deploy/bin/build-local-edge-endpoint-image-fips.sh
```

```shell
helm upgrade -i -n default edge-endpoint ./deploy/helm/groundlight-edge-endpoint \
  --set groundlightApiToken="${GROUNDLIGHT_API_TOKEN}" \
  --set edgeEndpointTag=dev
```

Helm sets `imagePullPolicy=Never` for the `dev` tag so Kubernetes uses the local image.

### Push to ECR (edge-endpoint)

```shell
# Tag is based on the current git commit; the script prints it
./deploy/bin/build-push-edge-endpoint-image.sh
```

```shell
helm upgrade -i -n default edge-endpoint edge-endpoint/groundlight-edge-endpoint \
  --set groundlightApiToken="${GROUNDLIGHT_API_TOKEN}" \
  --set edgeEndpointTag="<your-image-tag>"
```

### Inference image

Built from zuuul (`predictors/serving/`). See that repo's serving README, then pass
`--set inferenceTag=<your-image-tag>` (or `inferenceTag=dev` for a local build).

`--set inferenceServer=triton` runs inference pods on NVIDIA Triton Inference Server instead of the
FastAPI server. It uses the `<inferenceTag>-triton` image (for example `release-triton`), which is
x86_64 only and has no minimal variant, so keep arm64 and Jetson devices on `fastapi`.

After `helm upgrade` changes `inferenceServer`, the model updater moves each existing detector's
inference pods to the new server, one detector at a time. The new pod starts before the old one stops,
and the edge endpoint detects which server each pod runs, so detectors keep serving during the move.
Setting the value back moves them back.

The same happens after any upgrade that changes the inference pod template, such as a new `inferenceTag`
or a change to `inferenceDeployment.workers`, `cpuThreads`, or `inferenceMode`.
- **How it's detected.** Each inference pod template records a checksum of the chart's inference template
  (`groundlight.dev/pod-template-checksum`). Every `helm upgrade` restarts the edge-endpoint pod, and its
  model updater then moves each detector whose checksum differs from the current template's.
- **Not covered.** `inferenceDeployment.replicas` and `strategy` aren't part of the pod template, so existing
  deployments keep theirs, including a replica count set with `kubectl scale`.
- **Manual edits.** A pod template edit on one deployment, such as `kubectl set env WORKERS=8` for only a
  saturated OODD pod, survives model rollouts. The next upgrade that changes the inference pod template
  replaces it with the chart's template. Only the replica count is kept.
- **Duration.** Each move cold-loads one detector's pods, about 70 s for small models on a 4× T4 device, and
  longer for large ones. On a dense device a full pass takes a while (60 detectors is over an hour), and a
  new model for a detector waits until the pass reaches it.
- **Upgrading.** Deployments from a chart without the checksum count as outdated, so the first upgrade to a
  chart with it moves every detector once.

`--set inferenceMode=tensorrt` makes Triton inference pods serve each detector's TensorRT engine
through an `edge_pre -> TensorRT -> edge_post` ensemble instead of the pickled pipeline (the default,
`inferenceMode=python`). The request and response are the same, so the edge endpoint needs no change.
- **Where it applies.** Only with `inferenceServer=triton` on x86_64 GPU devices. Anywhere else
  (FastAPI, `inferenceFlavor=cpu`, Jetson) it renders as `python` without failing.
- **Artifacts.** The model version directory needs the detector's GLL `manifest.yaml`, `model.engine`
  (built by the TensorRT version the Triton image pins, for this GPU) and `model.engine.json`. A pod
  without usable artifacts, or without a usable GPU, logs why and serves python mode.
- **Engines from the cloud.** In tensorrt mode the model updater gets each detector's engine from the
  cloud's gll-engine endpoint (same API token and base URL as model downloads; the account needs edge model
  download enabled).
  - A `trt-runtime-probe` Job on the Triton image writes the node's GPU compute capability and the image's
    `GL_TENSORRT_VERSION` to `.trt-runtime.json` at the PVC root. It runs after every install and upgrade.
    Without the file (for example, a Triton image older than the variable), the updater requests nothing and
    every detector serves python mode.
  - The probe copies the inference pods' resources. Edge devices set no GPU limits, so it runs alongside the
    inference pods. With `values-eks.yaml` it requests `nvidia.com/gpu: 1` and stays Pending while the
    inference pods hold every GPU, so tensorrt mode on EKS isn't supported yet.
  - Each refresh cycle, for each detector's primary model (never OODD), the updater asks for the engine
    matching the current binary, the device, `tensorrt.engineBatch` and `tensorrt.enginePrecision`. It
    requests a build when none has been requested or the last build failed (at most once an hour per build;
    a failure is logged once), and serves python mode meanwhile. Once the build has succeeded, it checks the sidecar (binary, contract version, exact TensorRT
    version, compute capability), downloads the manifest and engine, verifies their digests and size, and
    writes them with `model.buf` and `engine_build_key.txt` into a new model version, which rolls only the
    primary pod. A pod whose `groundlight.dev/model-version` annotation is behind the version on disk (for
    example, after an OODD save failed once the primary version was written) rolls on the next cycle.
  - The server refusing (`precision_not_supported`, `pipeline_not_supported`, edge model download not
    enabled, a TensorRT mismatch) is logged once per model binary, and the detector keeps serving what it
    serves. A refusal holds for the runtime it was given, so a new `.trt-runtime.json` asks again. When the
    environment builds no engines for the device (`engine_builder_not_configured`), the updater asks again
    only every 15 minutes to 4 hours; other request failures back off from 2 to 30 minutes per detector. Both
    keep growing until a whole request step (including any build request) succeeds. A download or verification failure keeps the
    current version and is retried after 10 minutes, backing off to 6 hours.
  - Changing `tensorrt.engineBatch` or `tensorrt.enginePrecision` requests new engines, and each detector
    rolls once its new engine is ready.
- **Rollout.** Changing `inferenceMode` changes the rendered inference pod template (and therefore
  `groundlight.dev/pod-template-checksum`), so after `helm upgrade` the model updater moves existing
  detector pods to the new mode one detector at a time.
- **GPU.** In tensorrt mode `tritonserver` itself runs the engine, so it gets the pod's GPU and, with
  `gpuSharing=mps`, joins MPS: a pod takes `inferenceDeployment.workers + 1` MPS client slots, all on one
  GPU (plus `tensorrt.postInstances` with `tensorrt.postDevice=cuda`). See zuuul's
  `predictors/serving/README.md` ("Inference mode").
- **Tuning.** The `tensorrt` values set the launcher's `GL_TENSORRT_*` variables on inference pods in
  tensorrt mode. Leave a value `null` to keep the launcher's default.

  | Value | Variable | Allowed | Launcher default |
  |---|---|---|---|
  | `tensorrt.postDevice` | `GL_TENSORRT_POST_DEVICE` | `cpu`, `cuda` | `cpu` |
  | `tensorrt.postInstances` | `GL_TENSORRT_POST_INSTANCES` | integer from 1 to 999999999 | 1 |
  | `tensorrt.postThreads` | `GL_TENSORRT_POST_THREADS` | integer from 1 to 999999999 | 2 |
  | `tensorrt.engineQueueDelayUs` | `GL_TENSORRT_ENGINE_QUEUE_DELAY_US` | integer from 0 to 999999999 | 2000 |
  | `tensorrt.postQueueDelayUs` | `GL_TENSORRT_POST_QUEUE_DELAY_US` | integer from 0 to 999999999 | 1000 |

  An invalid value fails `helm install` / `helm upgrade`, in any mode. Where the mode resolves to `python`,
  the values render nothing and NOTES says they have no effect. Changing one changes the inference pod
  template, so the model updater moves existing detectors one at a time, as for `inferenceMode`.
  `inferenceDeployment.extraEnvs`, where the chart has it, appends arbitrary env vars in every mode without
  checks; if both set the same `GL_TENSORRT_*` name, the pod gets it twice and the later entry wins.

  `tensorrt.engineBatch` (`opt`/`max`, default 4/8, `1 <= opt <= max <= 256`) and `tensorrt.enginePrecision`
  (`fp16`, `fp32`, or `null` for the server's default) choose the engines the model updater requests (see
  "Engines from the cloud"). They're set on the model updater only, as `GL_TENSORRT_ENGINE_OPT_BATCH_SIZE`,
  `GL_TENSORRT_ENGINE_MAX_BATCH_SIZE` and `GL_TENSORRT_ENGINE_PRECISION`, are also validated in any mode, and
  don't change the inference pod template.

`--set gpuSharing=mps` lets Triton inference pods share each GPU through CUDA MPS. Without it the GPU
time-slices between the pods' separate CUDA contexts; with it their kernels run side by side.
- **Where it applies.** Only with `inferenceServer=triton` on x86_64 GPU devices. Anywhere else (FastAPI,
  `inferenceFlavor=cpu`, Jetson) it renders as `none` without failing, so it is safe to set fleet-wide.
- **The daemon.** The chart runs one MPS control daemon per node (`edge-endpoint-mps-control-daemon`,
  using the Triton image). The NVIDIA runtime supplies the MPS binaries from the host driver.
  - It only reports ready after a test client has joined MPS.
  - If the host driver install lacks `nvidia-cuda-mps-control` or `nvidia-cuda-mps-server` (on Ubuntu they
    come from `nvidia-compute-utils-<version>`), the daemon logs which one is missing, writes the reason to
    `gl-unavailable` in its pipe directory, and stays up without becoming ready instead of crash-looping.
  - A Triton pod waits for the daemon before joining. If the daemon reports MPS unavailable, never becomes
    ready, or every GPU has `mps.maxClientsPerGpu` MPS clients, the pod runs time-sliced and its
    `gl_process_mps_client` gauge reads 0. An unavailable daemon doesn't make the pod wait.
- **Restarts.** `helm upgrade` never replaces the daemon's pod (`updateStrategy: OnDelete`), because when
  the daemon stops, its MPS server stops with it.
  - A Triton pod whose next CUDA call needs that server fails it. The image then stops tritonserver, so the
    pod restarts and rejoins MPS, or comes back time-sliced if no daemon is ready.
  - Other pods keep serving until they make such a call or are moved.
  - If the daemon pod crashes or is deleted, the DaemonSet recreates it in seconds.
  - Turning MPS on moves existing detectors one at a time, as for `inferenceServer`. Turning it off removes
    the daemon right away, and the model updater then moves every detector to a time-sliced pod.
  - After a host driver upgrade, delete the daemon's pod or reboot the node. The old daemon keeps serving
    the driver version it started with, which the pods' newly loaded `libcuda` can't join.
- **Shared GPU faults.** On Volta and newer, a fatal GPU fault in one MPS client (an illegal memory access or a
  device-side assert) is reported to every client on that GPU, so one bad detector restarts every Triton pod on
  its GPU. Time-sliced pods keep such a fault to the pod that caused it. The pods recover by restarting, as when
  the daemon restarts.
- **Driver and GPU.** The chart doesn't check the driver version. Nothing about MPS changes the driver the
  Triton image already needs to run CUDA.
  - The MPS client is part of `libcuda`, so it should talk to the MPS server of the same driver version. The
    NVIDIA runtime injects `nvidia-cuda-mps-control` and `libcuda` from the host driver into both the daemon
    and the pods, so they match. The Triton image must not ship its own `libcuda` (for example a
    `cuda-compat` package) ahead of the injected one on the library path. The daemon runs the same image,
    so its test client would then fail to join MPS, the daemon would never become ready, and the pods would
    run time-sliced.
  - NVIDIA caps the clients per MPS server by GPU architecture: 16 before Volta, 48 on Volta and Turing, 60 on
    Ampere and later (CUDA 13.0, R580 drivers). The default `mps.maxClientsPerGpu=44` suits Volta and
    newer. Pods never join MPS on an older GPU; they run time-sliced there.
  - The daemon's test client logs `NVIDIA driver <version>` before it tries to join MPS, so `kubectl logs`
    on the daemon pod names the driver even when the test fails.
- **Status page.** `/status/resources.json` counts MPS pods in `system.gpu.mps_client_pods`. NVML can't
  attribute GPU utilization to an MPS client, so such a pod's per-detector utilization is `null`. Its
  VRAM is still reported.

Triton inference pods on GPU devices spread their model instances (`inferenceDeployment.workers`) across GPUs,
with or without MPS.
- **The placement ledger.** Pods that start together, after a node restart or a new edge config, all see the
  same NVML state, because a pod's instances only appear in NVML once their stubs have initialized CUDA. So
  each pod chooses its GPUs under a lock on a ledger in `/run/groundlight/gpu-placement`, a hostPath every
  Triton GPU pod mounts, and records its choice before tritonserver starts. `/run` is tmpfs, so the ledger
  empties whenever the node's pods all stop. Entries for pods that have exited are dropped at the next
  placement.
- **Where it applies.** The ledger identifies each pod by its tritonserver's host PID, so it needs
  `inferenceDeployment.hostPID` as well as `hostPathVolumes`. With either off, as in `values-eks.yaml`,
  Triton pods don't get the ledger and each places its instances on its own.
- **Upgrading.** Inference pods created by an older chart don't mount the ledger. On its first start with a
  chart that does, the model updater moves every existing Triton detector to the new pod template one
  detector at a time, as when `inferenceServer` changes. With the default rollout strategy, each move starts
  the detector's new pod before it stops the old one, so the device needs memory for one extra inference pod
  while it runs. On a device with many detectors this takes a while, and it also picks up the current
  `inferenceTag` and `inferenceDeployment.workers`. FastAPI and CPU devices aren't affected.
- **Older images.** An inference image that predates the ledger ignores it. An image that uses it, run by a
  chart that doesn't mount it, spreads each pod's instances from a random starting GPU.

Until FastAPI is retired, two rules keep older charts working:
- The plain inference tags (`release`, `pre-release`, `latest`) always point at FastAPI images. Charts
  from before `inferenceServer` existed pull them and probe FastAPI's `/health/*` endpoints.
- The edge endpoint keeps its FastAPI client, because devices on older charts also pull the newest
  edge-endpoint image.

### Image tag knobs

`imageTag` is the shared default for both images.
`edgeEndpointTag` and `inferenceTag` override that default for one image only.
