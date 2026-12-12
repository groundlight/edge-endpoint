# Load Testing the Edge Endpoint

This directory contains scripts to comprehensively test an edge endpoint's performance, infrastructure resilience, and deployment capabilities. These include concurrent client load testing, memory pressure testing with multiple inference pods, and model rollout validation. The tools here are actively under development and may be changed at any time. 


## Setting up an Edge Endpoint
An edge endpoint should be set up on the machine where you want to perform load testing. Follow the steps in the [main README](/README.md). 

## Advanced Configuration of the Edge Endpoint
You may want to configure both the edge endpoint and the inference server containers to have the optimal number of workers. A general guideline is that your number of edge endpoint workers shouldn't exceed the number of CPU cores on your machine. Try to set your number of inference workers to maximize GPU utilization (if using a GPU).

**To configure edge endpoint workers**: Set `uvicornWorkers` (default `8`) in [values.yaml](/deploy/helm/groundlight-edge-endpoint/values.yaml), or pass `--set uvicornWorkers=<n>` to the helm command. If NGINX runs out of connections under load (clients see "Remote end closed connection without response"), raise `nginxWorkerConnections` (default `4096`) the same way.

**To configure inference server workers** (uvicorn workers for FastAPI inference pods, model instances for Triton): Set `inferenceDeployment.workers` (default `1`) in [values.yaml](/deploy/helm/groundlight-edge-endpoint/values.yaml), or pass `--set inferenceDeployment.workers=<n>` to the helm command. It applies to inference deployments created after the change, so delete the existing `inferencemodel-*` deployments if you want them to pick it up.

Some trial and error will likely be necessary to figure out the ideal configuration.

After setting these config options, you should run/re-run the helm upgrade command to deploy with your new configuration. 


## Running the Tests

Before running any of the test scripts, ensure you have set `GROUNDLIGHT_API_TOKEN` and `GROUNDLIGHT_ENDPOINT`, for example:
```
export GROUNDLIGHT_API_TOKEN="<YOUR-GROUNDLIGHT-API-TOKEN>"
export GROUNDLIGHT_ENDPOINT="http://<EDGE-ENDPOINT-IP>:30101"
```

For each test script below, run it with `--help` to see all available CLI options.

### Specifying a pipeline to test

`multiple_client_throughput_test.py` and `simple_ee_test.py` both support `--edge-pipeline-config`.

- **Named pipeline config**: pass `--edge-pipeline-config <pipeline_config_name>`.
- **Custom YAML-defined pipeline**: do *not* pass `--edge-pipeline-config`. Run the script once to trigger detector creation, configure the detector pipeline in Admin, then run the script again.

If `--edge-pipeline-config` is omitted, the detector's current/default edge pipeline is used.

### Multiple Client Throughput Test

#### Purpose
Tests the Edge Endpoint's ability to handle concurrent client load by spawning multiple client processes that ramp up gradually from 1 to N workers, measuring throughput and latency over time. During the test, system utilization (CPU/GPU/RAM/VRAM) is sampled by polling the Edge Endpoint's `/status/resources.json` and included in the generated artifacts.

#### System utilization sampling
Sampling cadence is controlled by `--system-sample-interval-seconds` (default 5s). Two notes:
* Only system-level totals (`system.cpu_utilization_pct.total`, `system.ram_bytes`, `system.gpu.compute_utilization_pct.total`, `system.gpu.vram_bytes`) are recorded. Per-detector / `loading_detectors` / `other` buckets are intentionally ignored.
* GPU/VRAM is fresh-on-call (~1s NVML ring buffer). CPU/RAM is bounded by the Kubernetes Metrics Server cadence (~15s default refresh). Adjacent samples will show GPU swinging while CPU/RAM stays flat — that is expected, not a bug.

#### Usage
```
uv run python multiple_client_throughput_test.py DETECTOR_MODE [options]
```

#### Outputs
After the load test finishes, it automatically parses the results and writes a timestamped directory under `load-testing/load_tests/` containing:
* `load_test.log`: raw request + utilization events
* `load_test_results.json`: inputs, summary outputs, and run metadata
* `throughput_and_system_utilization_over_time.png`: throughput/errors/expected vs CPU/GPU/RAM/VRAM
* `time_vs_latency.png`: latency over time vs number of clients

#### Evaluate
Review the generated plots and `load_test_results.json`.

### Edge vs Cloud Inference Comparison

#### Purpose
Compares edge vs cloud inference side-by-side for a MULTI_CLASS detector to investigate cases where the edge endpoint returns lower-confidence or different answers than cloud. Each run creates a fresh PrimingGroup seeded from the detector's edge pipeline MLB and a fresh primed detector, then re-runs recent source images through both and prints a comparison table.

#### Usage
```
uv run python compare_edge_cloud_inference.py DETECTOR_ID
```

Requires `GROUNDLIGHT_API_TOKEN` and `GROUNDLIGHT_ENDPOINT` (edge). Automatically uses the detector's designated edge pipeline (falls back to the active pipeline if none is set). Fetches up to 50 recent image queries from the source detector via cloud (configurable with `--max-iqs`), then configures the edge endpoint for that detector in `NO_CLOUD` mode (edge-only inference, no cloud escalation). Creates cloud resources (PrimingGroup + primed detector) in the `Edge Endpoint Confidence Diagnosis` group. Run with `--help` for full details.

### Memory Pressure Test

#### Purpose
Tests the Edge Endpoint's resilience under memory pressure by spawning multiple inference pods simultaneously.

#### Usage
1. Uninstall the Edge Endpoint with `helm uninstall -n default edge-endpoint` (for repeatable results, it's usually best to start from zero).
1. Run the script: `uv run python memory_pressure_test.py NUM_DETECTORS DETECTOR_MODE`. Currently the script supports `BINARY` and `COUNT` modes.
1. Observe that the script prints errors like `Failed to connect to Groundlight`. This is normal because you haven't installed it yet.
1. Helm install the Edge Endpoint according to the instructions in the [deploy README](../deploy/README.md). Once the endpoint comes online, the script will be able to communicate with it, and the test's timer will start.
1. The script will run until all detectors receive an edge answer in a single iteration, which means that all requested inference pods have come online. The script will report the amount of time it took for all pods to come online. 

#### Configuration
You can experiment with different edge configurations in `configs/edge-config.yaml`. Generally, it's worthwhile to at least test the following configurations:
1. No configurations: install with `--set requireConfiguredDetectors=false` so the Edge Endpoint spawns inference pods as they are requested. With the default (`true`), queries for detectors that are not in the edge config are rejected.
1. Edge Answers with escalation: add the following configuration for each of your detectors. 
    ```
    detectors:
        - detector_id: "det_xxxxxx"
            edge_inference_config: "edge_answers_with_escalation"
    ```
#### Evaluate
Below are some commands that are commonly run to evaluate the performance of the Edge Endpoint during this load test. 
1. CPU memory utilization: `htop`.
1. GPU VRAM utilization: `nvtop`. Check that GPU VRAM utilization is evenly spread across all available GPUs. 
1. Inference pod status: `watch kubectl get pods -n edge`. Check that all pods are online and that no restarts occurred.

### Detector Resource Benchmark

#### Purpose
Measures per-detector VRAM and RAM on a running Edge Endpoint across a YAML-defined matrix of `(mode, pipeline, n, image_size)`.

#### Usage
```
uv run python measure_ram_and_vram_usage.py PIPELINES_YAML --device-name DEVICE [options]
```

See `benchmark_pipelines.yaml` for the input format. Each mode block requires `image_sizes` and `pipelines`; non-BINARY modes may also set `n`. The script expands the cartesian product into one measurement per combination.

The first run per pipeline can take several minutes while detectors train. Cloud training runs concurrently, so wall-time is bounded by the slowest detector, not the sum. Subsequent runs reuse already-trained detectors.

#### Outputs
A timestamped run directory under `load-testing/benchmark_results/` with `results.csv` (one row per `(mode, pipeline, n, image_width, image_height)`), run metadata, an input snapshot, and a breakdown plot updated after each batch.

#### Resuming
Pass `--resume <run-dir>` to skip measurements already recorded in that run's CSV.

### Lens Benchmark

#### Purpose
Tests throughput and system utilization across **three lens shapes** (`single_binary`, `single_bbox`, `bbox_to_binary`) while sweeping independent dimensions — objects per frame, cameras (parallel workers) per lens, and detector copies — in a single run. Provisioning is one-shot (all detectors created and trained upfront); the edge config is ramped per-run so VRAM/compute footprint tracks the active set. See [`app_benchmark/README.md`](app_benchmark/README.md) for full details on config format, output schema, and detector lifecycle.

#### Usage
```
cd load-testing
GROUNDLIGHT_API_TOKEN=... uv run app_benchmark app_benchmark/configs/example.yaml \
    --device-name g4dn-xlarge-t4
```

`--device-name` is required — it identifies the host in all output artifacts. Pass `--notes` for free-form annotations (driver version, power mode, etc.). Run `uv run app_benchmark --help` for all flags.

#### Outputs
A timestamped directory under `load-testing/benchmark_results/` containing:
* `summary.md`: primary view — environment block, lens config table, per-run overview, cross-run plots, and per-worker stats
* `summary.json`: machine-readable cross-run summary
* `plots/`: cross-run system utilization (2×2 grid) and per-lens FPS overlays
* `run_NN/`: per-run logs (`system.log`, per-camera `.log` files) and drill-down plots

#### Evaluate
Open `summary.md` in the timestamped results directory. The overview table shows per-lens mean FPS and whether each lens hit its target FPS (≥95% of frames). Cross-run plots show how utilization and throughput evolve as the sweep progresses.
