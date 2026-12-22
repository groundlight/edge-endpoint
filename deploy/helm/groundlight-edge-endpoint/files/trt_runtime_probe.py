"""Writes the node's TensorRT runtime for the model updater: its GPUs' compute capability and the Triton image's
TensorRT version.

Runs on the Triton image under the NVIDIA runtime (the chart's trt-runtime-probe Job, in tensorrt mode). The compute
capability comes from libcuda, or from NVML when libcuda can't report it; the TensorRT version comes from
GL_TENSORRT_VERSION, which the Triton image sets. The model updater requests engines for exactly this runtime and
stays in python mode while the file is missing, so when either value can't be found the probe removes the file rather
than leave one written for an older image or GPU.

Usage: python trt_runtime_probe.py <output path>
"""

import ctypes
import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

TENSORRT_VERSION_ENV = "GL_TENSORRT_VERSION"
CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR = 75
CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR = 76


def check(result: int, call: str) -> None:
    if result != 0:
        raise RuntimeError(f"{call} failed with error {result}")


def cuda_compute_capabilities(lib=None) -> list[str]:
    lib = lib or ctypes.CDLL("libcuda.so.1")
    check(lib.cuInit(0), "cuInit")
    count = ctypes.c_int()
    check(lib.cuDeviceGetCount(ctypes.byref(count)), "cuDeviceGetCount")
    capabilities = []
    for ordinal in range(count.value):
        device = ctypes.c_int()
        check(lib.cuDeviceGet(ctypes.byref(device), ordinal), "cuDeviceGet")
        major, minor = ctypes.c_int(), ctypes.c_int()
        check(
            lib.cuDeviceGetAttribute(ctypes.byref(major), CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR, device),
            "cuDeviceGetAttribute",
        )
        check(
            lib.cuDeviceGetAttribute(ctypes.byref(minor), CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MINOR, device),
            "cuDeviceGetAttribute",
        )
        capabilities.append(f"{major.value}.{minor.value}")
    return capabilities


def nvml_compute_capabilities(lib=None) -> list[str]:
    lib = lib or ctypes.CDLL("libnvidia-ml.so.1")
    check(lib.nvmlInit_v2(), "nvmlInit_v2")
    try:
        count = ctypes.c_uint()
        check(lib.nvmlDeviceGetCount_v2(ctypes.byref(count)), "nvmlDeviceGetCount_v2")
        capabilities = []
        for index in range(count.value):
            handle = ctypes.c_void_p()
            check(lib.nvmlDeviceGetHandleByIndex_v2(index, ctypes.byref(handle)), "nvmlDeviceGetHandleByIndex_v2")
            major, minor = ctypes.c_int(), ctypes.c_int()
            check(
                lib.nvmlDeviceGetCudaComputeCapability(handle, ctypes.byref(major), ctypes.byref(minor)),
                "nvmlDeviceGetCudaComputeCapability",
            )
            capabilities.append(f"{major.value}.{minor.value}")
        return capabilities
    finally:
        lib.nvmlShutdown()


def compute_capabilities(probes=(cuda_compute_capabilities, nvml_compute_capabilities)) -> list[str]:
    """Every GPU's compute capability, from the first probe that sees any GPU."""
    errors = []
    for probe in probes:
        try:
            capabilities = probe()
        except (OSError, AttributeError, RuntimeError) as e:
            errors.append(f"{probe.__name__}: {e}")
            continue
        if capabilities:
            return capabilities
        errors.append(f"{probe.__name__}: no GPUs")
    raise RuntimeError("; ".join(errors))


def capability_key(capability: str) -> tuple[int, int]:
    major, minor = capability.split(".")
    return int(major), int(minor)


class MissingTensorRTVersionError(RuntimeError):
    """The Triton image doesn't set GL_TENSORRT_VERSION. Retrying can't change the image's environment."""


def runtime(env, probes=(cuda_compute_capabilities, nvml_compute_capabilities)) -> dict:
    tensorrt_version = (env.get(TENSORRT_VERSION_ENV) or "").strip()
    if not tensorrt_version:
        raise MissingTensorRTVersionError(f"{TENSORRT_VERSION_ENV} is not set; this Triton image predates it")
    capabilities = compute_capabilities(probes)
    return {
        # The lowest one, so an engine requested for it fits every GPU an inference pod may be placed on.
        "compute_capability": min(capabilities, key=capability_key),
        "compute_capabilities": capabilities,
        "tensorrt_version": tensorrt_version,
        "probed_at": datetime.now(timezone.utc).isoformat(),
    }


def write_atomically(path: Path, data: dict) -> None:
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w") as f:
            json.dump(data, f, indent=2)
        os.chmod(temporary, 0o644)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def main(argv: list[str], env=os.environ, probes=(cuda_compute_capabilities, nvml_compute_capabilities)) -> int:
    if len(argv) != 2:  # noqa: PLR2004
        print(__doc__, file=sys.stderr)
        return 2
    output = Path(argv[1])
    try:
        data = runtime(env, probes)
    except MissingTensorRTVersionError as e:
        # An older Triton image is an expected state: the model updater just doesn't request engines. Exit 0 so
        # Kubernetes doesn't retry a Job that can never succeed and leave it Failed (BackoffLimitExceeded).
        print(f"No TensorRT runtime for the model updater ({e}); removing {output}", file=sys.stderr)
        output.unlink(missing_ok=True)
        return 0
    except RuntimeError as e:
        print(f"No TensorRT runtime for the model updater ({e}); removing {output}", file=sys.stderr)
        output.unlink(missing_ok=True)
        return 1
    write_atomically(output, data)
    print(f"Wrote {output}: {json.dumps(data)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
