"""Tests for the chart's TensorRT runtime probe (deploy/helm/groundlight-edge-endpoint/files/trt_runtime_probe.py)."""

# ruff: noqa: N802 - the fakes keep libcuda's and NVML's function names.

import ctypes
import importlib.util
import json
from pathlib import Path

import pytest

from app.core.tensorrt_engines import load_runtime

SCRIPT = Path(__file__).parents[2] / "deploy/helm/groundlight-edge-endpoint/files/trt_runtime_probe.py"


@pytest.fixture
def probe():
    spec = importlib.util.spec_from_file_location("trt_runtime_probe", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _set(pointer, value) -> None:
    ctypes.cast(pointer, ctypes.POINTER(type(pointer._obj)))[0] = value


class FakeCuda:
    """libcuda's device calls, for GPUs with the given (major, minor) compute capabilities."""

    MAJOR_ATTRIBUTE = 75  # CU_DEVICE_ATTRIBUTE_COMPUTE_CAPABILITY_MAJOR

    def __init__(self, capabilities, init_result=0):
        self.capabilities = capabilities
        self.init_result = init_result

    def cuInit(self, flags):
        return self.init_result

    def cuDeviceGetCount(self, count):
        _set(count, len(self.capabilities))
        return 0

    def cuDeviceGet(self, device, ordinal):
        _set(device, ordinal)
        return 0

    def cuDeviceGetAttribute(self, value, attribute, device):
        major, minor = self.capabilities[device.value]
        _set(value, major if attribute == self.MAJOR_ATTRIBUTE else minor)
        return 0


class FakeNvml:
    def __init__(self, capabilities):
        self.capabilities = capabilities
        self.shut_down = False

    def nvmlInit_v2(self):
        return 0

    def nvmlDeviceGetCount_v2(self, count):
        _set(count, len(self.capabilities))
        return 0

    def nvmlDeviceGetHandleByIndex_v2(self, index, handle):
        _set(handle, index + 1)
        return 0

    def nvmlDeviceGetCudaComputeCapability(self, handle, major, minor):
        cc = self.capabilities[handle.value - 1]
        _set(major, cc[0])
        _set(minor, cc[1])
        return 0

    def nvmlShutdown(self):
        self.shut_down = True
        return 0


def test_cuda_reports_every_gpu(probe):
    assert probe.cuda_compute_capabilities(FakeCuda([(12, 0), (8, 9)])) == ["12.0", "8.9"]


def test_cuda_errors_raise(probe):
    with pytest.raises(RuntimeError, match="cuInit failed with error 100"):
        probe.cuda_compute_capabilities(FakeCuda([(12, 0)], init_result=100))


def test_nvml_reports_every_gpu_and_shuts_down(probe):
    nvml = FakeNvml([(8, 6)])
    assert probe.nvml_compute_capabilities(nvml) == ["8.6"]
    assert nvml.shut_down


def test_nvml_is_the_fallback(probe):
    def cuda():
        raise OSError("libcuda.so.1: cannot open shared object file")

    assert probe.compute_capabilities((cuda, lambda: ["8.9"])) == ["8.9"]


def test_no_gpus_anywhere_is_an_error(probe):
    with pytest.raises(RuntimeError, match="no GPUs"):
        probe.compute_capabilities((lambda: [], lambda: []))


def test_main_writes_the_runtime_the_updater_reads(probe, tmp_path: Path):
    output = tmp_path / ".trt-runtime.json"
    env = {"GL_TENSORRT_VERSION": "10.16.1.11"}

    assert probe.main(["probe", str(output)], env, (lambda: ["12.0", "8.6"],)) == 0

    data = json.loads(output.read_text())
    assert data["compute_capability"] == "8.6"  # the lowest, so an engine for it fits every GPU
    assert data["compute_capabilities"] == ["12.0", "8.6"]
    assert data["tensorrt_version"] == "10.16.1.11"
    assert [p.name for p in tmp_path.iterdir()] == [".trt-runtime.json"]
    runtime = load_runtime(str(output))
    assert runtime.compute_capability == "8.6" and runtime.tensorrt_version == "10.16.1.11"


@pytest.mark.parametrize("env", [{}, {"GL_TENSORRT_VERSION": "  "}])
def test_main_removes_the_file_and_succeeds_when_the_image_has_no_tensorrt_version(probe, tmp_path: Path, env):
    """An older Triton image is expected. The Job must not fail and retry, since the image can't change."""
    output = tmp_path / ".trt-runtime.json"
    output.write_text("{}")  # from an older image

    assert probe.main(["probe", str(output)], env, (lambda: ["12.0"],)) == 0
    assert not output.exists()


def test_main_removes_the_file_when_no_gpu_is_found(probe, tmp_path: Path):
    output = tmp_path / ".trt-runtime.json"
    output.write_text("{}")

    assert probe.main(["probe", str(output)], {"GL_TENSORRT_VERSION": "10.16.1.11"}, (lambda: [],)) == 1
    assert not output.exists()
