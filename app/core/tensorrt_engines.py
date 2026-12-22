"""TensorRT engines for inference pods in tensorrt mode, requested and downloaded by the model updater.

When INFERENCE_MODE is "tensorrt", each refresh cycle asks the cloud's gll-engine endpoint for an engine built from a
detector's primary model binary for this device: the GPUs' compute capability and the Triton image's TensorRT version
(from TRT_RUNTIME_PATH, written by the chart's probe on the Triton image) and the configured batch profile and
precision. The first cycle that finds no build requests one, and a failed build is requested again at most once an
hour. Once a build has succeeded, its sidecar is checked against this device, and the manifest and engine are
downloaded and verified into a directory next to the model versions. The model updater then writes them into a new
model version with model.buf, and the inference pod's launcher serves the engine. Until then, and whenever a step fails, the detector keeps serving python mode.
"""

import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http import HTTPStatus
from typing import Any

import requests

from app.core.file_paths import TRT_RUNTIME_PATH
from app.core.groundlight_client import groundlight_client

logger = logging.getLogger(__name__)

INFERENCE_MODE_ENV = "INFERENCE_MODE"
OPT_BATCH_SIZE_ENV = "GL_TENSORRT_ENGINE_OPT_BATCH_SIZE"
MAX_BATCH_SIZE_ENV = "GL_TENSORRT_ENGINE_MAX_BATCH_SIZE"
PRECISION_ENV = "GL_TENSORRT_ENGINE_PRECISION"
DEFAULT_OPT_BATCH_SIZE = 4
DEFAULT_MAX_BATCH_SIZE = 8
MAX_SUPPORTED_BATCH_SIZE = 256
PRECISIONS = ("fp16", "fp32")

# Files the inference pod's launcher reads from a model version directory, plus the build they came from.
MANIFEST_FILENAME = "manifest.yaml"
ENGINE_FILENAME = "model.engine"
ENGINE_SIDECAR_FILENAME = "model.engine.json"
ENGINE_BUILD_KEY_FILENAME = "engine_build_key.txt"
ENGINE_FILES = (MANIFEST_FILENAME, ENGINE_FILENAME, ENGINE_SIDECAR_FILENAME, ENGINE_BUILD_KEY_FILENAME)
ENGINE_DOWNLOAD_PREFIX = ".engine-"

ENGINE_CONTRACT_VERSION = "2"
AMPERE_PLUS_MIN_COMPUTE_CAPABILITY = (8, 0)

REQUEST_TIMEOUT_S = 10
# (connect, read) for downloads. The read timeout bounds each wait for the next chunk, not the whole download, so
# large engines on slow links finish.
DOWNLOAD_TIMEOUT_S = (10, 120)
DOWNLOAD_CHUNK_BYTES = 1 << 20
MAX_MANIFEST_BYTES = 16 << 20

# A build is requested at most once per interval for the same detector and build key, including again after it failed.
BUILD_REQUEST_INTERVAL_S = 60 * 60
# 503 engine_builder_not_configured means this environment builds no engines for the device's target.
BUILDER_UNAVAILABLE_BACKOFF_S = (15 * 60, 4 * 60 * 60)
TRANSIENT_ERROR_BACKOFF_S = (2 * 60, 30 * 60)
# A succeeded build that fails verification or download is retried, but not every cycle.
ENGINE_FAILURE_BACKOFF_S = (10 * 60, 6 * 60 * 60)

STATUS_NOT_REQUESTED = "not_requested"
STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"
STATUS_STALE = "stale"

# Once an engine is staged for the current binary, runtime and settings, the server is asked again at most this often.
# It only needs to notice a server-side ENGINE_IDENTITY_VERSION bump, so steady-state polling stays cheap.
STEADY_STATE_CHECK_INTERVAL_S = 60 * 60
# A refusal can end server-side (the account enables edge model download, janzu catches up to the device's TensorRT
# version, a pipeline gets admitted), so a refused request is asked again after a long, growing wait.
REJECTED_BACKOFF_S = (60 * 60, 6 * 60 * 60)

ERROR_BUILDER_NOT_CONFIGURED = "engine_builder_not_configured"
# Statuses that refuse this request for this model binary, runtime and settings. They can end server-side, so they
# are retried on the REJECTED_BACKOFF_S schedule instead of being remembered for good.
REJECTED_STATUSES = frozenset({HTTPStatus.BAD_REQUEST, HTTPStatus.FORBIDDEN, HTTPStatus.NOT_FOUND, HTTPStatus.CONFLICT})


class EngineRequestError(Exception):
    """The gll-engine endpoint refused a request or couldn't be reached."""

    def __init__(self, message: str, status: int | None = None, code: str | None = None):
        super().__init__(message)
        self.status = status
        self.code = code

    @property
    def rejected(self) -> bool:
        return self.status in REJECTED_STATUSES

    @property
    def builder_unavailable(self) -> bool:
        return self.status == HTTPStatus.SERVICE_UNAVAILABLE and self.code == ERROR_BUILDER_NOT_CONFIGURED


class EngineVerificationError(Exception):
    """An engine or its sidecar doesn't match what this device needs or what the server promised."""


def parse_compute_capability(value: Any) -> tuple[int, int]:
    """'8.9' -> (8, 9). Raises ValueError for anything else."""
    if not isinstance(value, str):
        raise ValueError(f"Invalid compute capability {value!r}")
    match = re.fullmatch(r"(\d+)\.(\d+)", value.strip(), re.ASCII)
    if not match:
        raise ValueError(f"Invalid compute capability {value!r}")
    return int(match.group(1)), int(match.group(2))


@dataclass(frozen=True)
class TensorRTRuntime:
    """The device's GPUs and the Triton image's TensorRT version, as the runtime probe found them."""

    compute_capability: str
    compute_capabilities: tuple[str, ...]
    tensorrt_version: str


def load_runtime(path: str = TRT_RUNTIME_PATH) -> TensorRTRuntime:
    """Read the runtime probe's file. Raises FileNotFoundError when it's missing, ValueError when it's invalid."""
    with open(path) as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError(f"{path} is not a JSON object")
    tensorrt_version = data.get("tensorrt_version")
    if not isinstance(tensorrt_version, str) or not tensorrt_version.strip():
        raise ValueError(f"{path} has no tensorrt_version")
    compute_capability = data.get("compute_capability")
    parse_compute_capability(compute_capability)
    capabilities = data.get("compute_capabilities") or [compute_capability]
    if not isinstance(capabilities, list):
        raise ValueError(f"{path} has invalid compute_capabilities")
    for capability in capabilities:
        parse_compute_capability(capability)
    return TensorRTRuntime(
        compute_capability=str(compute_capability),
        compute_capabilities=tuple(str(c) for c in capabilities),
        tensorrt_version=tensorrt_version.strip(),
    )


@dataclass(frozen=True)
class EngineRequestSettings:
    """The batch profile and precision every engine request asks for."""

    opt_batch_size: int = DEFAULT_OPT_BATCH_SIZE
    max_batch_size: int = DEFAULT_MAX_BATCH_SIZE
    precision: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> "EngineRequestSettings":
        """Read the chart's GL_TENSORRT_ENGINE_* variables. Raises ValueError for invalid values."""

        def batch_size(name: str, default: int) -> int:
            value = env.get(name) or str(default)
            try:
                return int(value)
            except ValueError:
                raise ValueError(f"{name} must be an integer, got {value!r}") from None

        opt = batch_size(OPT_BATCH_SIZE_ENV, DEFAULT_OPT_BATCH_SIZE)
        maximum = batch_size(MAX_BATCH_SIZE_ENV, DEFAULT_MAX_BATCH_SIZE)
        if not 1 <= opt <= maximum <= MAX_SUPPORTED_BATCH_SIZE:
            raise ValueError(
                f"{OPT_BATCH_SIZE_ENV}={opt} and {MAX_BATCH_SIZE_ENV}={maximum} must satisfy "
                f"1 <= opt <= max <= {MAX_SUPPORTED_BATCH_SIZE}"
            )
        precision = (env.get(PRECISION_ENV) or "").strip().lower() or None
        if precision is not None and precision not in PRECISIONS:
            raise ValueError(f"{PRECISION_ENV} must be one of {PRECISIONS}, got {precision!r}")
        return cls(opt_batch_size=opt, max_batch_size=maximum, precision=precision)

    def request_params(self, runtime: TensorRTRuntime) -> dict[str, Any]:
        params: dict[str, Any] = {
            "compute_capability": runtime.compute_capability,
            "trt_version": runtime.tensorrt_version,
            "max_batch_size": self.max_batch_size,
            "opt_batch_size": self.opt_batch_size,
        }
        # Without a precision the server picks the default for the detector's architecture.
        if self.precision is not None:
            params["precision"] = self.precision
        return params


@dataclass(frozen=True)
class EngineInfo:
    """One gll-engine response: an engine build's identity and state, and its artifacts once it has succeeded."""

    build_key: str
    status: str
    model_binary_id: str | None = None
    engine_target: str | None = None
    precision: str | None = None
    engine_url: str | None = None
    manifest_url: str | None = None
    manifest_sha256: str | None = None
    metadata: dict | None = None
    error_code: str | None = None
    error_message: str | None = None

    @classmethod
    def from_response(cls, body: Any) -> "EngineInfo":
        if not isinstance(body, dict) or not isinstance(body.get("build_key"), str) or not body["build_key"]:
            raise EngineRequestError(f"Malformed gll-engine response: {body!r}")
        if not isinstance(body.get("status"), str):
            raise EngineRequestError(f"gll-engine response for build {body['build_key']} has no status")

        def text(name: str) -> str | None:
            value = body.get(name)
            return value if isinstance(value, str) and value else None

        metadata = body.get("metadata")
        return cls(
            build_key=body["build_key"],
            status=body["status"].strip().lower(),
            model_binary_id=text("model_binary_id"),
            engine_target=text("engine_target"),
            precision=text("precision"),
            engine_url=text("engine_url"),
            manifest_url=text("manifest_url"),
            manifest_sha256=text("manifest_sha256"),
            metadata=metadata if isinstance(metadata, dict) else None,
            error_code=text("error_code"),
            error_message=text("error_message"),
        )


class GLLEngineClient:
    """The cloud's gll-engine endpoint, reached through the same base URL and API token as fetch-model-urls."""

    def __init__(
        self,
        base_url: str,
        headers: Callable[[], dict[str, str]],
        verify: bool = True,
        session: Any = requests,
    ):
        self.base_url = base_url.rstrip("/")
        self.headers = headers
        self.verify = verify
        self.session = session

    @classmethod
    def from_groundlight_client(cls) -> "GLLEngineClient":
        api_client = groundlight_client().api_client
        return cls(
            base_url=api_client.configuration.host,
            headers=api_client._headers,
            verify=api_client.configuration.verify_ssl,
        )

    def url(self, detector_id: str) -> str:
        return f"{self.base_url}/v1/edge/gll-engine/{detector_id}/"

    def get(self, detector_id: str, params: dict[str, Any]) -> EngineInfo:
        return self._request("GET", detector_id, params=params)

    def post(self, detector_id: str, params: dict[str, Any]) -> EngineInfo:
        return self._request("POST", detector_id, json=params)

    def _request(self, method: str, detector_id: str, **kwargs: Any) -> EngineInfo:
        try:
            response = self.session.request(
                method,
                self.url(detector_id),
                headers=self.headers(),
                verify=self.verify,
                timeout=REQUEST_TIMEOUT_S,
                **kwargs,
            )
        except requests.exceptions.RequestException as e:
            raise EngineRequestError(f"{method} gll-engine for {detector_id} failed: {e}") from e
        try:
            body = response.json()
        except ValueError:
            body = None
        # With no build requested yet, GET answers 404 with the build's identity and status "not_requested".
        if response.status_code in (HTTPStatus.OK, HTTPStatus.ACCEPTED) or (
            response.status_code == HTTPStatus.NOT_FOUND
            and isinstance(body, dict)
            and "build_key" in body
            and "status" in body
        ):
            return EngineInfo.from_response(body)
        code = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), str) else None
        detail = body.get("message") if isinstance(body, dict) else None
        raise EngineRequestError(
            f"{method} gll-engine for {detector_id} returned {response.status_code}"
            + (f" {code}" if code else "")
            + (f": {detail}" if detail else ""),
            status=response.status_code,
            code=code,
        )


def verify_engine_metadata(  # noqa: PLR0912
    metadata: dict | None, model_binary_id: str, runtime: TensorRTRuntime
) -> None:
    """Raise EngineVerificationError unless the sidecar describes an engine for this binary that this device can run."""
    if not isinstance(metadata, dict):
        raise EngineVerificationError("the response has no engine sidecar")
    if metadata.get("model_binary_id") != model_binary_id:
        raise EngineVerificationError(
            f"sidecar model_binary_id {metadata.get('model_binary_id')!r} is not {model_binary_id!r}"
        )
    if str(metadata.get("engine_contract_version")) != ENGINE_CONTRACT_VERSION:
        raise EngineVerificationError(
            f"sidecar engine_contract_version {metadata.get('engine_contract_version')!r} "
            f"is not {ENGINE_CONTRACT_VERSION!r}"
        )
    if metadata.get("tensorrt_version") != runtime.tensorrt_version:
        raise EngineVerificationError(
            f"sidecar tensorrt_version {metadata.get('tensorrt_version')!r} is not the device's "
            f"{runtime.tensorrt_version!r}"
        )
    device_capabilities = [parse_compute_capability(c) for c in runtime.compute_capabilities]
    level = metadata.get("hardware_compatibility_level")
    if level == "AMPERE_PLUS":
        if min(device_capabilities) < AMPERE_PLUS_MIN_COMPUTE_CAPABILITY:
            raise EngineVerificationError(
                f"an AMPERE_PLUS engine needs compute capability 8.0 or higher, the device has "
                f"{', '.join(runtime.compute_capabilities)}"
            )
    elif level == "NATIVE":
        try:
            engine_capability = parse_compute_capability(metadata.get("compute_capability"))
        except ValueError:
            raise EngineVerificationError(
                f"sidecar compute_capability {metadata.get('compute_capability')!r} is invalid"
            ) from None
        if any(c != engine_capability for c in device_capabilities):
            raise EngineVerificationError(
                f"a NATIVE engine for compute capability {metadata.get('compute_capability')} can't run on "
                f"{', '.join(runtime.compute_capabilities)}"
            )
    else:
        raise EngineVerificationError(f"sidecar hardware_compatibility_level {level!r} is not supported")
    digest = metadata.get("engine_sha384")
    if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{96}", digest.lower()):
        raise EngineVerificationError("sidecar engine_sha384 is missing or invalid")
    size = metadata.get("engine_size_bytes")
    if isinstance(size, bool) or not isinstance(size, int) or size <= 0:
        raise EngineVerificationError("sidecar engine_size_bytes is missing or invalid")


def download_file(url: str, destination: str, algorithm: str, max_bytes: int, session: Any = requests) -> str:
    """Stream `url` into `destination` and return its hex digest. Raises EngineVerificationError past max_bytes."""
    digest = hashlib.new(algorithm)
    size = 0
    with session.get(url, stream=True, timeout=DOWNLOAD_TIMEOUT_S) as response:
        if response.status_code != HTTPStatus.OK:
            raise EngineVerificationError(f"download returned HTTP {response.status_code}")
        with open(destination, "wb") as f:
            for chunk in response.iter_content(chunk_size=DOWNLOAD_CHUNK_BYTES):
                size += len(chunk)
                if size > max_bytes:
                    raise EngineVerificationError(f"download is larger than {max_bytes} bytes")
                digest.update(chunk)
                f.write(chunk)
    return digest.hexdigest()


def download_engine(engine: EngineInfo, model_dir: str, session: Any = requests) -> str:
    """Download and verify `engine`'s artifacts into a new directory in `model_dir`, holding ENGINE_FILES.

    The directory is on the same filesystem as the model versions, so its files move into a version's staging
    directory with a rename. On any failure it is removed and the error raised.
    """
    if not engine.engine_url or not engine.manifest_url or not engine.manifest_sha256:
        raise EngineVerificationError("the succeeded build has no engine_url, manifest_url or manifest_sha256")
    metadata = engine.metadata or {}
    size = metadata.get("engine_size_bytes")
    if (
        isinstance(size, bool)
        or not isinstance(size, int)
        or size <= 0
        or not isinstance(metadata.get("engine_sha384"), str)
    ):
        raise EngineVerificationError("the sidecar has no positive engine_size_bytes or no engine_sha384")
    for stale in os.listdir(model_dir):
        if stale.startswith(ENGINE_DOWNLOAD_PREFIX):
            shutil.rmtree(os.path.join(model_dir, stale), ignore_errors=True)
    directory = tempfile.mkdtemp(prefix=ENGINE_DOWNLOAD_PREFIX, dir=model_dir)
    try:
        manifest_digest = download_file(
            engine.manifest_url, os.path.join(directory, MANIFEST_FILENAME), "sha256", MAX_MANIFEST_BYTES, session
        )
        if not hmac.compare_digest(manifest_digest, engine.manifest_sha256.lower()):
            raise EngineVerificationError("manifest sha256 doesn't match manifest_sha256")
        engine_path = os.path.join(directory, ENGINE_FILENAME)
        engine_digest = download_file(engine.engine_url, engine_path, "sha384", metadata["engine_size_bytes"], session)
        if os.path.getsize(engine_path) != metadata["engine_size_bytes"]:
            raise EngineVerificationError(
                f"engine is {os.path.getsize(engine_path)} bytes, the sidecar says {metadata['engine_size_bytes']}"
            )
        if not hmac.compare_digest(engine_digest, metadata["engine_sha384"].lower()):
            raise EngineVerificationError("engine sha384 doesn't match the sidecar's engine_sha384")
        with open(os.path.join(directory, ENGINE_SIDECAR_FILENAME), "w") as f:
            json.dump(metadata, f, indent=2, sort_keys=True)
        with open(os.path.join(directory, ENGINE_BUILD_KEY_FILENAME), "w") as f:
            f.write(engine.build_key)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return directory


def engine_build_key_on_disk(version_dir: str) -> str | None:
    """The build key of the engine in a model version directory, or None if it doesn't hold a complete engine."""
    if not all(os.path.isfile(os.path.join(version_dir, name)) for name in ENGINE_FILES):
        return None
    with open(os.path.join(version_dir, ENGINE_BUILD_KEY_FILENAME)) as f:
        return f.read().strip() or None


class Backoff:
    """Exponential backoff per key: after each failure the key waits twice as long, up to a ceiling."""

    def __init__(self, base_s: float, max_s: float, clock: Callable[[], float]):
        self.base_s = base_s
        self.max_s = max_s
        self.clock = clock
        self._state: dict[Any, tuple[float, float]] = {}

    def active(self, key: Any) -> bool:
        state = self._state.get(key)
        return state is not None and self.clock() < state[0]

    def fail(self, key: Any) -> float:
        previous = self._state.get(key)
        delay = self.base_s if previous is None else min(previous[1] * 2, self.max_s)
        self._state[key] = (self.clock() + delay, delay)
        return delay

    def succeed(self, key: Any) -> None:
        self._state.pop(key, None)


class EngineDelivery:
    """Per-cycle engine requests for primary models, and their download. Holds the rate limits between cycles."""

    BUILDER = "builder"

    def __init__(  # noqa: PLR0913
        self,
        settings: EngineRequestSettings,
        client: GLLEngineClient | None = None,
        runtime_path: str = TRT_RUNTIME_PATH,
        clock: Callable[[], float] = time.monotonic,
        download_session: Any = requests,
    ):
        self.settings = settings
        self._client = client
        self.runtime_path = runtime_path
        self.clock = clock
        self.download_session = download_session
        # Keyed by detector, binary and request params, which hold the runtime's TensorRT version and compute
        # capability: a refusal for a stale runtime file doesn't outlive the file.
        self._rejected_backoff = Backoff(*REJECTED_BACKOFF_S, clock)
        # When the staged engine was last confirmed current by the server, and which build it was.
        self._staged_checked: dict[tuple[str, str, tuple], tuple[float, str]] = {}
        self._build_requested_at: dict[tuple[str, str], float] = {}
        self._builder_backoff = Backoff(*BUILDER_UNAVAILABLE_BACKOFF_S, clock)
        self._transient_backoff = Backoff(*TRANSIENT_ERROR_BACKOFF_S, clock)
        self._engine_backoff = Backoff(*ENGINE_FAILURE_BACKOFF_S, clock)
        self._logged: set[Any] = set()

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "EngineDelivery | None":
        """The model updater's engine delivery, or None outside tensorrt mode or with invalid settings."""
        mode = (env.get(INFERENCE_MODE_ENV) or "python").strip().lower()
        if mode != "tensorrt":
            logger.info(f"{INFERENCE_MODE_ENV}={mode}: the model updater doesn't request TensorRT engines")
            return None
        try:
            settings = EngineRequestSettings.from_env(env)
        except ValueError as e:
            logger.error(f"Not requesting TensorRT engines, every detector serves python mode: {e}")
            return None
        logger.info(f"Requesting TensorRT engines with {settings}")
        return cls(settings)

    @property
    def client(self) -> GLLEngineClient:
        if self._client is None:
            self._client = GLLEngineClient.from_groundlight_client()
        return self._client

    def _log_once(self, key: Any, level: int, message: str) -> None:
        if key not in self._logged:
            self._logged.add(key)
            logger.log(level, message)

    def _runtime(self) -> TensorRTRuntime | None:
        try:
            runtime = load_runtime(self.runtime_path)
        except FileNotFoundError:
            self._log_once(
                ("runtime", "missing"),
                logging.WARNING,
                f"No TensorRT runtime at {self.runtime_path} (written by the chart's runtime probe on the Triton "
                "image); not requesting engines until it appears",
            )
            return None
        except (OSError, ValueError) as e:
            self._log_once(("runtime", str(e)), logging.WARNING, f"Ignoring the TensorRT runtime file: {e}")
            return None
        self._log_once(("runtime", runtime), logging.INFO, f"TensorRT runtime: {runtime}")
        return runtime

    @staticmethod
    def _rejection_key(detector_id: str, model_binary_id: str, params: dict[str, Any]) -> tuple[str, str, tuple]:
        return detector_id, model_binary_id, tuple(sorted(params.items()))

    def _handle_request_error(
        self, detector_id: str, model_binary_id: str, params: dict[str, Any], error: EngineRequestError
    ) -> None:
        if error.rejected:
            # 400 (precision_not_supported, pipeline_not_supported, ...), 403 (edge model download not enabled),
            # 404 and 409 (TensorRT compatibility) hold for this binary, this runtime and these settings, until the
            # server changes. Asking again only after a long, growing wait lets the device recover without a restart.
            key = self._rejection_key(detector_id, model_binary_id, params)
            delay = self._rejected_backoff.fail(key)
            self._log_once(
                ("rejected", key, str(error)),
                logging.WARNING,
                f"No TensorRT engine for {detector_id} binary {model_binary_id}; it keeps serving what it serves now, "
                f"and the request is retried in {delay:.0f}s or later. {error}",
            )
        elif error.builder_unavailable:
            delay = self._builder_backoff.fail(self.BUILDER)
            logger.warning(f"Engine builds aren't configured for this device's target; asking again in {delay:.0f}s")
        else:
            delay = self._transient_backoff.fail(detector_id)
            logger.warning(f"Engine request for {detector_id} failed; retrying in {delay:.0f}s: {error}")

    def _note_status(self, engine: EngineInfo) -> None:
        # A build seen in any other state was rebuilt, so its next failure is logged once too.
        if engine.status != STATUS_FAILED:
            self._logged.discard(("failed", engine.build_key))

    def _step_succeeded(self, detector_id: str) -> None:
        self._builder_backoff.succeed(self.BUILDER)
        self._transient_backoff.succeed(detector_id)

    def ready_engine(  # noqa: PLR0911, PLR0912
        self, detector_id: str, model_binary_id: str, current_engine_build_key: str | None = None
    ) -> EngineInfo | None:
        """Advance the detector's engine one step, and return the build to download once it's ready for this device.

        `current_engine_build_key` is the build already staged on disk for this binary, if any. Once the server has
        confirmed that build is the current one, it isn't asked again for STEADY_STATE_CHECK_INTERVAL_S, unless the
        binary, runtime or settings change or the engine goes missing from disk (the key is then None).

        GETs the build for the detector's current binary and this device. If it hasn't been requested, or it failed,
        POSTs a request (at most once per BUILD_REQUEST_INTERVAL_S for the same build key). If it has succeeded and
        its sidecar fits this device, returns it. Otherwise returns None, and the detector keeps serving what it
        serves now. The builder and transient backoffs reset only once the whole step succeeds, so a failing POST
        keeps backing off.
        """
        if self._builder_backoff.active(self.BUILDER) or self._transient_backoff.active(detector_id):
            return None
        runtime = self._runtime()
        if runtime is None:
            return None
        params = self.settings.request_params(runtime)
        key = self._rejection_key(detector_id, model_binary_id, params)
        if self._rejected_backoff.active(key):
            return None
        if current_engine_build_key is not None:
            checked = self._staged_checked.get(key)
            if (
                checked is not None
                and checked[1] == current_engine_build_key
                and self.clock() - checked[0] < STEADY_STATE_CHECK_INTERVAL_S
            ):
                return None
        try:
            engine = self.client.get(detector_id, params)
        except EngineRequestError as e:
            self._handle_request_error(detector_id, model_binary_id, params, e)
            return None
        # The server answered, so a refusal for this key has ended.
        self._rejected_backoff.succeed(key)
        self._logged = {marker for marker in self._logged if not (marker[0] == "rejected" and marker[1] == key)}
        self._note_status(engine)
        if (
            current_engine_build_key is not None
            and engine.status == STATUS_SUCCEEDED
            and engine.build_key == current_engine_build_key
        ):
            self._staged_checked[key] = (self.clock(), engine.build_key)
        else:
            self._staged_checked.pop(key, None)

        if engine.model_binary_id is not None and engine.model_binary_id != model_binary_id:
            # The cloud's served pipeline changed between fetch-model-urls and this request; next cycle catches up.
            self._step_succeeded(detector_id)
            logger.info(
                f"Engine build {engine.build_key} for {detector_id} is for binary {engine.model_binary_id}, "
                f"not {model_binary_id}; waiting for the next cycle"
            )
            return None

        if engine.status == STATUS_FAILED:
            # Builds can fail transiently (for example while the builders roll), so a failed build is requested again.
            self._log_once(
                ("failed", engine.build_key),
                logging.WARNING,
                f"Engine build {engine.build_key} for {detector_id} failed ({engine.error_code}: "
                f"{engine.error_message}); requesting it again at most every {BUILD_REQUEST_INTERVAL_S}s, "
                f"{detector_id} keeps serving python mode",
            )
        if engine.status in (STATUS_NOT_REQUESTED, STATUS_STALE, STATUS_FAILED):
            if self._request_build(detector_id, model_binary_id, engine, params):
                self._step_succeeded(detector_id)
            return None
        self._step_succeeded(detector_id)
        if engine.status != STATUS_SUCCEEDED:
            logger.debug(f"Engine build {engine.build_key} for {detector_id} is {engine.status}")
            return None

        if self._engine_backoff.active(engine.build_key):
            return None
        try:
            verify_engine_metadata(engine.metadata, model_binary_id, runtime)
        except EngineVerificationError as e:
            delay = self._engine_backoff.fail(engine.build_key)
            logger.warning(
                f"Not downloading engine build {engine.build_key} for {detector_id}: {e}; "
                f"checking again in {delay:.0f}s"
            )
            return None
        return engine

    def _request_build(
        self, detector_id: str, model_binary_id: str, engine: EngineInfo, params: dict[str, Any]
    ) -> bool:
        """POST a build request unless one went out within BUILD_REQUEST_INTERVAL_S. False if the POST failed."""
        key = (detector_id, engine.build_key)
        requested_at = self._build_requested_at.get(key)
        if requested_at is not None and self.clock() - requested_at < BUILD_REQUEST_INTERVAL_S:
            return True
        try:
            requested = self.client.post(detector_id, params)
        except EngineRequestError as e:
            self._handle_request_error(detector_id, model_binary_id, params, e)
            return False
        self._build_requested_at[key] = self.clock()
        self._note_status(requested)
        logger.info(
            f"Requested TensorRT engine build {requested.build_key} for {detector_id} binary {model_binary_id} "
            f"({requested.status})"
        )
        return True

    def download(self, engine: EngineInfo, model_dir: str) -> str | None:
        """Download and verify a ready engine into `model_dir`. Returns the directory holding ENGINE_FILES, or None."""
        try:
            directory = download_engine(engine, model_dir, self.download_session)
        except (EngineVerificationError, requests.exceptions.RequestException, OSError) as e:
            delay = self._engine_backoff.fail(engine.build_key)
            logger.warning(f"Engine build {engine.build_key} failed to download: {e}; retrying in {delay:.0f}s")
            return None
        self._engine_backoff.succeed(engine.build_key)
        logger.info(f"Downloaded and verified TensorRT engine build {engine.build_key}")
        return directory
