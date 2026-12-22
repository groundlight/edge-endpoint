"""TensorRT engine requests, verification and downloads for the model updater (app.core.tensorrt_engines)."""

import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any

import pytest
import requests

from app.core import tensorrt_engines as te
from app.core.tensorrt_engines import (
    EngineDelivery,
    EngineInfo,
    EngineRequestError,
    EngineRequestSettings,
    EngineVerificationError,
    GLLEngineClient,
    TensorRTRuntime,
)

DET = "det_abc"
BINARY = "mlb_123"
TRT = "10.16.1.11"
ENGINE_BYTES = b"engine-bytes" * 100
MANIFEST_BYTES = b"model:\n  architecture: rfdetr\n"
RUNTIME = TensorRTRuntime(compute_capability="12.0", compute_capabilities=("12.0",), tensorrt_version=TRT)

_NO_JSON = object()


def sidecar(**overrides: Any) -> dict:
    metadata = {
        "model_binary_id": BINARY,
        "engine_contract_version": "2",
        "tensorrt_version": TRT,
        "hardware_compatibility_level": "AMPERE_PLUS",
        "compute_capability": "8.9",
        "engine_sha384": hashlib.sha384(ENGINE_BYTES).hexdigest(),
        "engine_size_bytes": len(ENGINE_BYTES),
    }
    metadata.update(overrides)
    return {k: v for k, v in metadata.items() if v is not _NO_JSON}


def engine_body(status: str = "succeeded", build_key: str = "bk1", **overrides: Any) -> dict:
    body = {
        "build_key": build_key,
        "status": status,
        "model_binary_id": BINARY,
        "engine_target": "ampere_plus",
        "precision": "fp32",
        "engine_url": "https://s3/engine" if status == "succeeded" else None,
        "manifest_url": "https://s3/manifest" if status == "succeeded" else None,
        "manifest_sha256": hashlib.sha256(MANIFEST_BYTES).hexdigest() if status == "succeeded" else None,
        "metadata": sidecar() if status == "succeeded" else None,
        "error_code": None,
        "error_message": None,
    }
    body.update(overrides)
    return body


def engine(status: str = "succeeded", **overrides: Any) -> EngineInfo:
    return EngineInfo.from_response(engine_body(status, **overrides))


class FakeResponse:
    def __init__(self, status_code: int, body: Any = _NO_JSON, content: bytes = b""):
        self.status_code = status_code
        self._body = body
        self._content = content

    def json(self) -> Any:
        if self._body is _NO_JSON:
            raise ValueError("no JSON")
        return self._body

    def iter_content(self, chunk_size: int):
        for start in range(0, len(self._content), chunk_size):
            yield self._content[start : start + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeSession:
    """Answers request() from a queue, and get() (downloads) from a URL map."""

    def __init__(self, responses: list | None = None, downloads: dict | None = None):
        self.responses = list(responses or [])
        self.downloads = downloads or {}
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method: str, url: str, **kwargs: Any):
        self.calls.append((method, url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def get(self, url: str, **kwargs: Any):
        self.calls.append(("DOWNLOAD", url, kwargs))
        response = self.downloads[url]
        if isinstance(response, Exception):
            raise response
        return response


def client(*responses: Any) -> tuple[GLLEngineClient, FakeSession]:
    session = FakeSession(list(responses))
    return GLLEngineClient("https://api.example/device-api/", lambda: {"x-api-token": "tok"}, True, session), session


class FakeClient:
    """A GLLEngineClient stand-in: each get()/post() pops the next result (an EngineInfo or an exception)."""

    def __init__(self, gets: list | None = None, posts: list | None = None):
        self.gets = list(gets or [])
        self.posts = list(posts or [])
        self.calls: list[tuple[str, str, dict]] = []

    def _next(self, queue: list, method: str, detector_id: str, params: dict):
        self.calls.append((method, detector_id, params))
        result = queue.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def get(self, detector_id: str, params: dict) -> EngineInfo:
        return self._next(self.gets, "GET", detector_id, params)

    def post(self, detector_id: str, params: dict) -> EngineInfo:
        return self._next(self.posts, "POST", detector_id, params)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def runtime_file(tmp_path: Path) -> Path:
    path = tmp_path / ".trt-runtime.json"
    path.write_text(
        json.dumps({"compute_capability": "12.0", "compute_capabilities": ["12.0"], "tensorrt_version": TRT})
    )
    return path


def delivery(runtime_file: Path, fake: FakeClient, clock: Clock | None = None, **settings: Any) -> EngineDelivery:
    return EngineDelivery(
        EngineRequestSettings(**settings), client=fake, runtime_path=str(runtime_file), clock=clock or Clock()
    )


# Settings


def test_settings_default_to_the_chart_defaults():
    assert EngineRequestSettings.from_env({}) == EngineRequestSettings(
        opt_batch_size=4, max_batch_size=8, precision=None
    )


def test_settings_read_the_chart_variables():
    settings = EngineRequestSettings.from_env(
        {te.OPT_BATCH_SIZE_ENV: "8", te.MAX_BATCH_SIZE_ENV: "16", te.PRECISION_ENV: "FP16"}
    )
    assert settings == EngineRequestSettings(opt_batch_size=8, max_batch_size=16, precision="fp16")


@pytest.mark.parametrize(
    "env",
    [
        {te.OPT_BATCH_SIZE_ENV: "9", te.MAX_BATCH_SIZE_ENV: "8"},
        {te.OPT_BATCH_SIZE_ENV: "0"},
        {te.MAX_BATCH_SIZE_ENV: "257", te.OPT_BATCH_SIZE_ENV: "4"},
        {te.MAX_BATCH_SIZE_ENV: "eight"},
        {te.PRECISION_ENV: "int8"},
    ],
)
def test_invalid_settings_are_refused(env):
    with pytest.raises(ValueError):
        EngineRequestSettings.from_env(env)


def test_request_params_leave_precision_to_the_server_unless_set():
    assert EngineRequestSettings().request_params(RUNTIME) == {
        "compute_capability": "12.0",
        "trt_version": TRT,
        "max_batch_size": 8,
        "opt_batch_size": 4,
    }
    assert EngineRequestSettings(precision="fp32").request_params(RUNTIME)["precision"] == "fp32"


def test_delivery_is_off_outside_tensorrt_mode():
    assert EngineDelivery.from_env({}) is None
    assert EngineDelivery.from_env({te.INFERENCE_MODE_ENV: "python"}) is None
    assert EngineDelivery.from_env({te.INFERENCE_MODE_ENV: "tensorrt", te.OPT_BATCH_SIZE_ENV: "99"}) is None
    on = EngineDelivery.from_env({te.INFERENCE_MODE_ENV: "tensorrt", te.MAX_BATCH_SIZE_ENV: "16"})
    assert on is not None and on.settings.max_batch_size == 16


# Runtime file


def test_runtime_file(tmp_path: Path):
    path = tmp_path / "rt.json"
    path.write_text(json.dumps({"compute_capability": "8.9", "tensorrt_version": " 10.16.1.11 "}))
    assert te.load_runtime(str(path)) == TensorRTRuntime("8.9", ("8.9",), TRT)


@pytest.mark.parametrize("value", [8.9, None, 8, "8.\u00b2", "\u0668.\u0669", "8", "8.9.1", "", "x.y"])
def test_compute_capability_must_be_an_ascii_major_dot_minor_string(value):
    with pytest.raises(ValueError, match="Invalid compute capability"):
        te.parse_compute_capability(value)


def test_compute_capability_parses_with_surrounding_whitespace():
    assert te.parse_compute_capability(" 12.0 ") == (12, 0)


@pytest.mark.parametrize("compute_capability", [8.9, "\u0668.\u0669"])
def test_a_runtime_file_needs_an_ascii_string_compute_capability(tmp_path: Path, compute_capability):
    path = tmp_path / "rt.json"
    path.write_text(json.dumps({"compute_capability": compute_capability, "tensorrt_version": TRT}))
    with pytest.raises(ValueError):
        te.load_runtime(str(path))


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        json.dumps({"compute_capability": "8.9"}),
        json.dumps({"compute_capability": "x", "tensorrt_version": TRT}),
    ],
)
def test_invalid_runtime_files_are_refused(tmp_path: Path, content: str):
    path = tmp_path / "rt.json"
    path.write_text(content)
    with pytest.raises(ValueError):
        te.load_runtime(str(path))


# Client


def test_get_sends_query_params_with_the_sdk_base_url_and_token():
    gll, session = client(FakeResponse(200, engine_body("queued")))

    info = gll.get(DET, {"compute_capability": "12.0", "max_batch_size": 8})

    method, url, kwargs = session.calls[0]
    assert (method, url) == ("GET", "https://api.example/device-api/v1/edge/gll-engine/det_abc/")
    assert kwargs["params"] == {"compute_capability": "12.0", "max_batch_size": 8}
    assert kwargs["headers"] == {"x-api-token": "tok"}
    assert kwargs["verify"] is True
    assert kwargs["timeout"] == te.REQUEST_TIMEOUT_S
    assert info.status == "queued" and info.build_key == "bk1"


def test_post_sends_a_json_body():
    gll, session = client(FakeResponse(202, engine_body("queued")))

    gll.post(DET, {"opt_batch_size": 4})

    method, _, kwargs = session.calls[0]
    assert method == "POST" and kwargs["json"] == {"opt_batch_size": 4} and "params" not in kwargs


def test_get_before_any_request_is_a_404_with_the_build_identity():
    gll, _ = client(FakeResponse(404, engine_body("not_requested", message="POST to initiate one.")))

    assert gll.get(DET, {}).status == "not_requested"


def test_status_is_lowercased_and_succeeded_fields_parse():
    gll, _ = client(FakeResponse(200, {**engine_body(), "status": "SUCCEEDED"}))

    info = gll.get(DET, {})

    assert info.status == "succeeded"
    assert info.metadata == sidecar() and info.engine_url == "https://s3/engine"


@pytest.mark.parametrize(
    "status, body, rejected, builder_unavailable",
    [
        (400, {"error": "precision_not_supported", "allowed": ["fp32"]}, True, False),
        (400, {"error": "pipeline_not_supported"}, True, False),
        (403, {"error": "Edge model download not enabled for this account"}, True, False),
        (404, {"error": "Detector det_abc not found"}, True, False),
        (409, {"error": "trt_version_mismatch"}, True, False),
        (503, {"error": "engine_builder_not_configured"}, False, True),
        (503, {"error": "something_else"}, False, False),
        (500, _NO_JSON, False, False),
        (502, {"error": "engine_metadata_corrupt"}, False, False),
    ],
)
def test_errors_are_classified(status, body, rejected, builder_unavailable):
    gll, _ = client(FakeResponse(status, body))

    with pytest.raises(EngineRequestError) as raised:
        gll.get(DET, {})

    assert raised.value.status == status
    assert raised.value.rejected is rejected
    assert raised.value.builder_unavailable is builder_unavailable


def test_connection_errors_are_transient():
    gll, _ = client(requests.exceptions.ConnectionError("down"))

    with pytest.raises(EngineRequestError) as raised:
        gll.get(DET, {})

    assert raised.value.status is None and not raised.value.rejected and not raised.value.builder_unavailable


def test_a_malformed_success_body_is_an_error():
    gll, _ = client(FakeResponse(200, {"status": "succeeded"}))

    with pytest.raises(EngineRequestError, match="Malformed"):
        gll.get(DET, {})


# Sidecar verification


@pytest.mark.parametrize("capabilities", [("12.0",), ("8.0",), ("8.6", "8.9")])
def test_ampere_plus_runs_on_any_gpu_from_8_0(capabilities):
    te.verify_engine_metadata(sidecar(), BINARY, TensorRTRuntime(min(capabilities), capabilities, TRT))


def test_native_runs_on_its_own_compute_capability():
    runtime = TensorRTRuntime("8.9", ("8.9", "8.9"), TRT)
    te.verify_engine_metadata(sidecar(hardware_compatibility_level="NATIVE", compute_capability="8.9"), BINARY, runtime)


@pytest.mark.parametrize(
    "metadata, runtime, reason",
    [
        (None, RUNTIME, "no engine sidecar"),
        (sidecar(model_binary_id="mlb_other"), RUNTIME, "model_binary_id"),
        (sidecar(engine_contract_version="1"), RUNTIME, "engine_contract_version"),
        (sidecar(tensorrt_version="10.16"), RUNTIME, "tensorrt_version"),
        (sidecar(tensorrt_version="10.16.1.12"), RUNTIME, "tensorrt_version"),
        (sidecar(), TensorRTRuntime("7.5", ("7.5",), TRT), "AMPERE_PLUS engine needs compute capability 8.0"),
        (sidecar(), TensorRTRuntime("7.5", ("7.5", "8.9"), TRT), "AMPERE_PLUS engine needs compute capability 8.0"),
        (sidecar(hardware_compatibility_level="NATIVE", compute_capability="8.9"), RUNTIME, "NATIVE engine"),
        (
            sidecar(hardware_compatibility_level="NATIVE", compute_capability="8.9"),
            TensorRTRuntime("8.9", ("8.9", "12.0"), TRT),
            "NATIVE engine",
        ),
        (sidecar(hardware_compatibility_level="NATIVE", compute_capability=None), RUNTIME, "compute_capability"),
        (sidecar(hardware_compatibility_level="SAME_COMPUTE_CAPABILITY"), RUNTIME, "hardware_compatibility_level"),
        (sidecar(hardware_compatibility_level=_NO_JSON), RUNTIME, "hardware_compatibility_level"),
        (sidecar(engine_sha384="abc"), RUNTIME, "engine_sha384"),
        (sidecar(engine_sha384=_NO_JSON), RUNTIME, "engine_sha384"),
        (sidecar(engine_size_bytes=0), RUNTIME, "engine_size_bytes"),
        (sidecar(engine_size_bytes=-1), RUNTIME, "engine_size_bytes"),
        (sidecar(engine_size_bytes=True), RUNTIME, "engine_size_bytes"),
        (sidecar(engine_size_bytes="12"), RUNTIME, "engine_size_bytes"),
    ],
)
def test_sidecar_mismatches_are_rejected(metadata, runtime, reason):
    with pytest.raises(EngineVerificationError, match=reason):
        te.verify_engine_metadata(metadata, BINARY, runtime)


# Downloads


def downloads(
    engine_content: bytes = ENGINE_BYTES, manifest_content: bytes = MANIFEST_BYTES, **overrides
) -> FakeSession:
    urls = {
        "https://s3/engine": FakeResponse(200, content=engine_content),
        "https://s3/manifest": FakeResponse(200, content=manifest_content),
    }
    urls.update(overrides)
    return FakeSession(downloads=urls)


def test_download_writes_every_launcher_file_and_the_build_key(tmp_path: Path):
    session = downloads()

    directory = te.download_engine(engine(), str(tmp_path), session)

    assert Path(directory).parent == tmp_path and Path(directory).name.startswith(te.ENGINE_DOWNLOAD_PREFIX)
    assert (Path(directory) / "model.engine").read_bytes() == ENGINE_BYTES
    assert (Path(directory) / "manifest.yaml").read_bytes() == MANIFEST_BYTES
    assert json.loads((Path(directory) / "model.engine.json").read_text()) == sidecar()
    assert (Path(directory) / "engine_build_key.txt").read_text() == "bk1"
    assert sorted(os.listdir(directory)) == sorted(te.ENGINE_FILES)
    assert all(call[2]["stream"] and call[2]["timeout"] == te.DOWNLOAD_TIMEOUT_S for call in session.calls)


@pytest.mark.parametrize(
    "session, reason",
    [
        (downloads(manifest_content=b"tampered"), "manifest sha256"),
        (downloads(engine_content=b"x" * len(ENGINE_BYTES)), "engine sha384"),
        (downloads(engine_content=ENGINE_BYTES + b"extra"), "larger than"),
        (downloads(engine_content=ENGINE_BYTES[:-1]), "bytes, the sidecar says"),
        (downloads(**{"https://s3/engine": FakeResponse(403)}), "HTTP 403"),
    ],
)
def test_download_failures_leave_nothing_behind(tmp_path: Path, session, reason):
    with pytest.raises(EngineVerificationError, match=reason):
        te.download_engine(engine(), str(tmp_path), session)

    assert os.listdir(tmp_path) == []


def test_a_broken_connection_mid_download_leaves_nothing_behind(tmp_path: Path):
    session = downloads(**{"https://s3/engine": requests.exceptions.ChunkedEncodingError("reset")})

    with pytest.raises(requests.exceptions.ChunkedEncodingError):
        te.download_engine(engine(), str(tmp_path), session)

    assert os.listdir(tmp_path) == []


@pytest.mark.parametrize("size", [True, False, 0, -1, "12", 1.5, None])
def test_download_needs_a_positive_integer_engine_size(tmp_path: Path, size):
    with pytest.raises(EngineVerificationError, match="engine_size_bytes"):
        te.download_engine(engine(metadata=sidecar(engine_size_bytes=size)), str(tmp_path), downloads())

    assert os.listdir(tmp_path) == []


def test_download_needs_the_manifest_url_and_digest(tmp_path: Path):
    with pytest.raises(EngineVerificationError, match="manifest_url"):
        te.download_engine(engine(manifest_url=None), str(tmp_path), downloads())
    with pytest.raises(EngineVerificationError, match="manifest_sha256"):
        te.download_engine(engine(manifest_sha256=None), str(tmp_path), downloads())


def test_download_removes_leftovers_of_an_interrupted_download(tmp_path: Path):
    (tmp_path / ".engine-old").mkdir()
    (tmp_path / ".engine-old" / "model.engine").write_bytes(b"partial")
    (tmp_path / "1").mkdir()

    directory = te.download_engine(engine(), str(tmp_path), downloads())

    assert sorted(os.listdir(tmp_path)) == sorted(["1", Path(directory).name])


def test_build_key_on_disk_needs_every_engine_file(tmp_path: Path):
    for name in te.ENGINE_FILES:
        (tmp_path / name).write_text("bk1" if name == te.ENGINE_BUILD_KEY_FILENAME else "x")
    assert te.engine_build_key_on_disk(str(tmp_path)) == "bk1"
    (tmp_path / "model.engine").unlink()
    assert te.engine_build_key_on_disk(str(tmp_path)) is None


# State machine


def test_without_the_runtime_file_nothing_is_requested(tmp_path: Path, caplog):
    fake = FakeClient()
    caplog.set_level(logging.WARNING)
    d = delivery(tmp_path / "missing.json", fake)

    assert d.ready_engine(DET, BINARY) is None
    assert d.ready_engine(DET, BINARY) is None

    assert fake.calls == []
    assert caplog.text.count("No TensorRT runtime") == 1


def test_not_requested_posts_once_with_the_same_params(runtime_file):
    clock = Clock()
    fake = FakeClient(gets=[engine("not_requested")] * 3, posts=[engine("queued")] * 2)
    d = delivery(runtime_file, fake, clock, precision="fp32")

    assert d.ready_engine(DET, BINARY) is None
    clock.now += 60
    assert d.ready_engine(DET, BINARY) is None

    gets = [c for c in fake.calls if c[0] == "GET"]
    posts = [c for c in fake.calls if c[0] == "POST"]
    assert len(gets) == 2 and len(posts) == 1
    assert (
        posts[0][2]
        == gets[0][2]
        == {
            "compute_capability": "12.0",
            "trt_version": TRT,
            "max_batch_size": 8,
            "opt_batch_size": 4,
            "precision": "fp32",
        }
    )

    clock.now += te.BUILD_REQUEST_INTERVAL_S
    d.ready_engine(DET, BINARY)
    assert len([c for c in fake.calls if c[0] == "POST"]) == 2  # still not requested an hour later: ask again


def test_a_new_build_key_is_requested_right_away(runtime_file):
    """A new batch profile or precision gives a new build key, which gets its own request."""
    fake = FakeClient(
        gets=[engine("not_requested", build_key="bk-1-4-8"), engine("not_requested", build_key="bk-1-8-16")],
        posts=[engine("queued", build_key="bk-1-4-8"), engine("queued", build_key="bk-1-8-16")],
    )
    d = delivery(runtime_file, fake)

    d.ready_engine(DET, BINARY)
    d.ready_engine(DET, BINARY)

    assert len([c for c in fake.calls if c[0] == "POST"]) == 2


@pytest.mark.parametrize("status", ["queued", "running", "pending", "something_new"])
def test_builds_in_progress_or_unknown_are_not_ready(runtime_file, status):
    fake = FakeClient(gets=[engine(status)])

    assert delivery(runtime_file, fake).ready_engine(DET, BINARY) is None
    assert [c[0] for c in fake.calls] == ["GET"]


def test_a_stale_build_is_requested_again(runtime_file):
    fake = FakeClient(gets=[engine("stale")], posts=[engine("queued")])

    delivery(runtime_file, fake).ready_engine(DET, BINARY)

    assert [c[0] for c in fake.calls] == ["GET", "POST"]


def test_a_failed_build_is_logged_once_and_requested_again_at_most_hourly(runtime_file, caplog):
    caplog.set_level(logging.WARNING)
    clock = Clock()
    failed = engine("failed", error_code="export_failed", error_message="boom")
    fake = FakeClient(gets=[failed] * 3, posts=[failed] * 2)
    d = delivery(runtime_file, fake, clock)

    assert d.ready_engine(DET, BINARY) is None
    clock.now += 60
    assert d.ready_engine(DET, BINARY) is None
    assert [c[0] for c in fake.calls] == ["GET", "POST", "GET"]

    clock.now += te.BUILD_REQUEST_INTERVAL_S
    assert d.ready_engine(DET, BINARY) is None
    assert [c[0] for c in fake.calls] == ["GET", "POST", "GET", "GET", "POST"]
    assert caplog.text.count("export_failed: boom") == 1


def test_a_rebuilt_build_that_fails_again_is_logged_again(runtime_file, caplog):
    caplog.set_level(logging.WARNING)
    clock = Clock()
    failed = engine("failed", error_code="export_failed", error_message="boom")
    fake = FakeClient(gets=[failed, engine("running"), failed], posts=[engine("queued")])
    d = delivery(runtime_file, fake, clock)

    for _ in range(3):
        clock.now += 60
        assert d.ready_engine(DET, BINARY) is None

    assert [c[0] for c in fake.calls] == ["GET", "POST", "GET", "GET"]  # the second failure is within the hour
    assert caplog.text.count("export_failed: boom") == 2


def test_a_failed_build_request_does_not_hold_off_the_retry(runtime_file, caplog):
    """Only a POST that went through starts the hourly interval; a failed one is retried after its backoff."""
    caplog.set_level(logging.WARNING)
    clock = Clock()
    fake = FakeClient(gets=[engine("not_requested")] * 2, posts=[EngineRequestError("down"), engine("queued")])
    d = delivery(runtime_file, fake, clock)

    d.ready_engine(DET, BINARY)
    assert f"retrying in {te.TRANSIENT_ERROR_BACKOFF_S[0]}s" in caplog.text
    clock.now += te.TRANSIENT_ERROR_BACKOFF_S[0]
    d.ready_engine(DET, BINARY)

    assert [c[0] for c in fake.calls] == ["GET", "POST", "GET", "POST"]


def test_a_failing_build_request_keeps_growing_its_backoff(runtime_file):
    """A successful GET doesn't reset the backoff while the POST after it keeps failing."""
    clock = Clock()
    unavailable = EngineRequestError("503", status=503, code="engine_builder_not_configured")
    fake = FakeClient(gets=[engine("not_requested")] * 3, posts=[unavailable] * 3)
    d = delivery(runtime_file, fake, clock)

    d.ready_engine(DET, BINARY)
    clock.now += te.BUILDER_UNAVAILABLE_BACKOFF_S[0]
    d.ready_engine(DET, BINARY)  # GET works, POST fails again: the wait doubles
    clock.now += te.BUILDER_UNAVAILABLE_BACKOFF_S[0]
    d.ready_engine(DET, BINARY)
    assert len(fake.calls) == 4
    clock.now += te.BUILDER_UNAVAILABLE_BACKOFF_S[0]
    d.ready_engine(DET, BINARY)
    assert len(fake.calls) == 6


def test_transient_build_request_failures_keep_growing_their_backoff(runtime_file):
    clock = Clock()
    fake = FakeClient(gets=[engine("not_requested")] * 3, posts=[EngineRequestError("down")] * 3)
    d = delivery(runtime_file, fake, clock)

    d.ready_engine(DET, BINARY)
    clock.now += te.TRANSIENT_ERROR_BACKOFF_S[0]
    d.ready_engine(DET, BINARY)
    clock.now += te.TRANSIENT_ERROR_BACKOFF_S[0]
    d.ready_engine(DET, BINARY)
    assert len(fake.calls) == 4
    clock.now += te.TRANSIENT_ERROR_BACKOFF_S[0]
    d.ready_engine(DET, BINARY)
    assert len(fake.calls) == 6


def test_a_successful_build_request_resets_the_backoff(runtime_file):
    clock = Clock()
    fake = FakeClient(
        gets=[engine("not_requested"), engine("not_requested"), EngineRequestError("down"), engine("queued")],
        posts=[EngineRequestError("down"), engine("queued")],
    )
    d = delivery(runtime_file, fake, clock)

    d.ready_engine(DET, BINARY)  # POST fails: 2 min
    clock.now += te.TRANSIENT_ERROR_BACKOFF_S[0]
    d.ready_engine(DET, BINARY)  # POST works: reset
    d.ready_engine(DET, BINARY)  # GET fails: 2 min again, not 4
    clock.now += te.TRANSIENT_ERROR_BACKOFF_S[0]
    d.ready_engine(DET, BINARY)

    assert [c[0] for c in fake.calls] == ["GET", "POST", "GET", "POST", "GET", "GET"]


def test_a_succeeded_build_that_fits_is_returned(runtime_file):
    fake = FakeClient(gets=[engine()])

    ready = delivery(runtime_file, fake).ready_engine(DET, BINARY)

    assert ready is not None and ready.build_key == "bk1"


def test_a_build_for_another_binary_waits_for_the_next_cycle(runtime_file):
    fake = FakeClient(gets=[engine("not_requested", model_binary_id="mlb_newer")])

    assert delivery(runtime_file, fake).ready_engine(DET, BINARY) is None
    assert [c[0] for c in fake.calls] == ["GET"]


def test_a_sidecar_mismatch_backs_off_before_checking_the_build_again(runtime_file, caplog):
    caplog.set_level(logging.WARNING)
    clock = Clock()
    mismatched = engine(metadata=sidecar(tensorrt_version="10.15.0.1"))
    fake = FakeClient(gets=[mismatched, mismatched, engine()])
    d = delivery(runtime_file, fake, clock)

    assert d.ready_engine(DET, BINARY) is None
    clock.now += 60
    assert d.ready_engine(DET, BINARY) is None
    assert caplog.text.count("Not downloading engine build bk1") == 1
    clock.now += te.ENGINE_FAILURE_BACKOFF_S[0]
    assert d.ready_engine(DET, BINARY) is not None


@pytest.mark.parametrize(
    "error",
    [
        EngineRequestError("400 precision_not_supported", status=400, code="precision_not_supported"),
        EngineRequestError("400 pipeline_not_supported", status=400, code="pipeline_not_supported"),
        EngineRequestError("403", status=403),
        EngineRequestError("409 trt_version_mismatch", status=409, code="trt_version_mismatch"),
    ],
)
def test_refusals_are_logged_once_per_binary_and_stop_requests(runtime_file, caplog, error):
    caplog.set_level(logging.WARNING)
    fake = FakeClient(gets=[error, engine("queued", model_binary_id="mlb_456")])
    d = delivery(runtime_file, fake)

    for _ in range(3):
        assert d.ready_engine(DET, BINARY) is None

    assert len(fake.calls) == 1
    assert caplog.text.count("No TensorRT engine for det_abc binary mlb_123") == 1
    # A new binary (a retrain) asks again.
    d.ready_engine(DET, "mlb_456")
    assert len(fake.calls) == 2


REFUSED = EngineRequestError("409 trt_version_mismatch", status=409, code="trt_version_mismatch")


def test_a_refusal_is_retried_after_an_hour_and_doubles_up_to_six(runtime_file, caplog):
    caplog.set_level(logging.WARNING)
    clock = Clock()
    fake = FakeClient(gets=[REFUSED] * 5)
    d = delivery(runtime_file, fake, clock)
    first, ceiling = te.REJECTED_BACKOFF_S
    assert (first, ceiling) == (3600, 6 * 3600)

    assert d.ready_engine(DET, BINARY) is None
    clock.now += first - 1
    assert d.ready_engine(DET, BINARY) is None
    assert len(fake.calls) == 1

    clock.now += 1  # an hour: asked again, refused again, so the wait doubles
    assert d.ready_engine(DET, BINARY) is None
    assert len(fake.calls) == 2
    clock.now += 2 * first - 1
    assert d.ready_engine(DET, BINARY) is None
    assert len(fake.calls) == 2
    clock.now += 1
    d.ready_engine(DET, BINARY)
    assert len(fake.calls) == 3

    clock.now += 4 * first  # 4h, then the 8h wait is capped at 6h
    d.ready_engine(DET, BINARY)
    assert len(fake.calls) == 4
    clock.now += ceiling - 1
    d.ready_engine(DET, BINARY)
    assert len(fake.calls) == 4
    clock.now += 1
    d.ready_engine(DET, BINARY)
    assert len(fake.calls) == 5
    assert caplog.text.count("No TensorRT engine for det_abc binary mlb_123") == 1


def test_a_refusal_heals_once_the_server_stops_refusing_and_is_logged_again_if_it_returns(runtime_file, caplog):
    caplog.set_level(logging.WARNING)
    clock = Clock()
    fake = FakeClient(gets=[REFUSED, engine("running"), REFUSED])
    d = delivery(runtime_file, fake, clock)

    d.ready_engine(DET, BINARY)
    clock.now += te.REJECTED_BACKOFF_S[0]
    assert d.ready_engine(DET, BINARY) is None  # the server accepts now
    assert len(fake.calls) == 2
    d.ready_engine(DET, BINARY)  # no longer held off
    assert len(fake.calls) == 3
    # The backoff started over, and the new refusal is reported again.
    clock.now += te.REJECTED_BACKOFF_S[0]
    assert caplog.text.count("No TensorRT engine for det_abc binary mlb_123") == 2


def test_a_refusal_holds_only_for_the_runtime_it_was_given(runtime_file):
    """A 409 for a stale runtime file (written by the previous image) doesn't outlive the file."""
    fake = FakeClient(
        gets=[
            EngineRequestError("409 trt_version_mismatch", status=409, code="trt_version_mismatch"),
            engine("queued"),
        ]
    )
    d = delivery(runtime_file, fake)

    d.ready_engine(DET, BINARY)
    d.ready_engine(DET, BINARY)
    assert len(fake.calls) == 1

    runtime_file.write_text(
        json.dumps({"compute_capability": "12.0", "compute_capabilities": ["12.0"], "tensorrt_version": "10.17.0.9"})
    )
    d.ready_engine(DET, BINARY)
    assert len(fake.calls) == 2
    assert fake.calls[1][2]["trt_version"] == "10.17.0.9"


def test_a_refused_build_request_stops_requests_for_the_binary(runtime_file):
    fake = FakeClient(
        gets=[engine("not_requested")],
        posts=[
            EngineRequestError("409 compute_capability_unavailable", status=409, code="compute_capability_unavailable")
        ],
    )
    d = delivery(runtime_file, fake)

    d.ready_engine(DET, BINARY)
    d.ready_engine(DET, BINARY)

    assert [c[0] for c in fake.calls] == ["GET", "POST"]


def staged_delivery(runtime_file: Path, gets: list, clock: Clock) -> tuple[EngineDelivery, FakeClient]:
    fake = FakeClient(gets=gets)
    return delivery(runtime_file, fake, clock), fake


def test_a_staged_engine_is_checked_at_most_hourly(runtime_file):
    clock = Clock()
    d, fake = staged_delivery(runtime_file, [engine()] * 3, clock)

    ready = d.ready_engine(DET, BINARY, current_engine_build_key="bk1")
    assert ready is not None  # the first check still asks the server
    assert len(fake.calls) == 1

    for _ in range(3):
        clock.now += 60
        assert d.ready_engine(DET, BINARY, current_engine_build_key="bk1") is None
    assert len(fake.calls) == 1

    clock.now = 1000.0 + te.STEADY_STATE_CHECK_INTERVAL_S
    assert d.ready_engine(DET, BINARY, current_engine_build_key="bk1") is not None
    assert len(fake.calls) == 2


def test_a_missing_staged_engine_is_checked_every_cycle(runtime_file):
    d, fake = staged_delivery(runtime_file, [engine()] * 3, Clock())

    d.ready_engine(DET, BINARY, current_engine_build_key="bk1")
    d.ready_engine(DET, BINARY)  # the engine is no longer on disk
    d.ready_engine(DET, BINARY)

    assert len(fake.calls) == 3


def test_a_different_build_on_disk_is_checked_right_away(runtime_file):
    d, fake = staged_delivery(runtime_file, [engine(), engine(build_key="bk2")], Clock())

    d.ready_engine(DET, BINARY, current_engine_build_key="bk1")
    d.ready_engine(DET, BINARY, current_engine_build_key="bk0")

    assert len(fake.calls) == 2


def test_a_server_side_new_build_replaces_the_staged_one_and_ends_the_throttle(runtime_file):
    """An ENGINE_IDENTITY_VERSION bump gives a new build key: it's returned to download, and no check is skipped."""
    clock = Clock()
    d, fake = staged_delivery(runtime_file, [engine(), engine(build_key="bk2"), engine(build_key="bk2")], clock)

    assert d.ready_engine(DET, BINARY, current_engine_build_key="bk1").build_key == "bk1"
    clock.now += te.STEADY_STATE_CHECK_INTERVAL_S
    assert d.ready_engine(DET, BINARY, current_engine_build_key="bk1").build_key == "bk2"
    clock.now += 60
    assert d.ready_engine(DET, BINARY, current_engine_build_key="bk1").build_key == "bk2"  # still not staged
    assert len(fake.calls) == 3


def test_a_new_binary_or_runtime_is_checked_right_away(runtime_file):
    d, fake = staged_delivery(runtime_file, [engine(), engine("queued"), engine("queued")], Clock())

    d.ready_engine(DET, BINARY, current_engine_build_key="bk1")
    d.ready_engine(DET, "mlb_456", current_engine_build_key="bk1")
    assert len(fake.calls) == 2

    runtime_file.write_text(
        json.dumps({"compute_capability": "12.0", "compute_capabilities": ["12.0"], "tensorrt_version": "10.17.0.9"})
    )
    d.ready_engine(DET, BINARY, current_engine_build_key="bk1")
    assert len(fake.calls) == 3


def test_a_staged_engine_that_is_no_longer_succeeded_is_not_throttled(runtime_file):
    clock = Clock()
    d, fake = staged_delivery(runtime_file, [engine(), engine("stale"), engine("stale")], clock)
    fake.posts = [engine("queued")] * 2

    d.ready_engine(DET, BINARY, current_engine_build_key="bk1")
    clock.now += te.STEADY_STATE_CHECK_INTERVAL_S
    d.ready_engine(DET, BINARY, current_engine_build_key="bk1")
    clock.now += 60
    d.ready_engine(DET, BINARY, current_engine_build_key="bk1")

    assert [c[0] for c in fake.calls].count("GET") == 3


def test_builder_not_configured_backs_off_slowly_for_every_detector(runtime_file):
    clock = Clock()
    unavailable = EngineRequestError("503", status=503, code="engine_builder_not_configured")
    fake = FakeClient(gets=[unavailable, unavailable, engine("queued")])
    d = delivery(runtime_file, fake, clock)

    d.ready_engine(DET, BINARY)
    clock.now += te.BUILDER_UNAVAILABLE_BACKOFF_S[0] - 1
    assert d.ready_engine(DET, BINARY) is None
    assert d.ready_engine("det_other", "mlb_other") is None
    assert len(fake.calls) == 1

    clock.now += 1
    d.ready_engine(DET, BINARY)  # second 503: the wait doubles
    assert len(fake.calls) == 2
    clock.now += te.BUILDER_UNAVAILABLE_BACKOFF_S[0]
    d.ready_engine(DET, BINARY)
    assert len(fake.calls) == 2
    clock.now += te.BUILDER_UNAVAILABLE_BACKOFF_S[0]
    d.ready_engine(DET, BINARY)
    assert len(fake.calls) == 3


def test_builder_not_configured_on_post_backs_off_too(runtime_file):
    fake = FakeClient(
        gets=[engine("not_requested")],
        posts=[EngineRequestError("503", status=503, code="engine_builder_not_configured")],
    )
    d = delivery(runtime_file, fake)

    d.ready_engine(DET, BINARY)
    d.ready_engine(DET, BINARY)

    assert [c[0] for c in fake.calls] == ["GET", "POST"]


def test_transient_errors_back_off_per_detector(runtime_file):
    clock = Clock()
    fake = FakeClient(gets=[EngineRequestError("down"), engine("queued"), engine("queued")])
    d = delivery(runtime_file, fake, clock)

    d.ready_engine(DET, BINARY)
    d.ready_engine(DET, BINARY)
    assert len(fake.calls) == 1
    d.ready_engine("det_other", "mlb_other")
    assert len(fake.calls) == 2
    clock.now += te.TRANSIENT_ERROR_BACKOFF_S[0]
    d.ready_engine(DET, BINARY)
    assert len(fake.calls) == 3


def test_a_failed_download_backs_off_before_the_build_is_offered_again(runtime_file, tmp_path: Path):
    clock = Clock()
    fake = FakeClient(gets=[engine(), engine()])
    d = delivery(runtime_file, fake, clock)
    d.download_session = downloads(engine_content=b"corrupt")
    model_dir = tmp_path / "primary"
    model_dir.mkdir()

    assert d.download(d.ready_engine(DET, BINARY), str(model_dir)) is None
    assert d.ready_engine(DET, BINARY) is None  # in backoff
    assert os.listdir(model_dir) == []

    clock.now += te.ENGINE_FAILURE_BACKOFF_S[0]
    d.download_session = downloads()
    fake.gets.append(engine())
    ready = d.ready_engine(DET, BINARY)
    assert ready is not None
    directory = d.download(ready, str(model_dir))
    assert directory is not None and (Path(directory) / "model.engine").read_bytes() == ENGINE_BYTES


def test_backoff_doubles_up_to_its_ceiling():
    clock = Clock()
    backoff = te.Backoff(10, 35, clock)

    assert [backoff.fail("k") for _ in range(4)] == [10, 20, 35, 35]
    assert backoff.active("k")
    backoff.succeed("k")
    assert not backoff.active("k")
