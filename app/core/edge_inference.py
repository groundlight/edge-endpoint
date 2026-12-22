import contextvars
import hashlib
import hmac
import json
import logging
import os
import shutil
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Optional

import requests
import yaml
from cachetools import TTLCache, cached
from fastapi import HTTPException, status
from groundlight.edge import EdgeEndpointConfig, InferenceConfig
from groundlight_openapi_client.api.edge_api import EdgeApi
from groundlight_openapi_client.exceptions import ApiException
from jinja2 import Template
from model import ModeEnum

from app.core.edge_config_manager import EdgeConfigManager
from app.core.escalation_cooldown import reserve_escalation_if_cooldown_elapsed
from app.core.file_paths import MODEL_REPOSITORY_PATH
from app.core.groundlight_client import groundlight_client
from app.core.inference_server import (
    INFER_PATHS,
    READINESS_PATHS,
    InferenceServer,
    configured_inference_server,
    decode_triton_infer_response,
    encode_triton_infer_request,
)
from app.core.naming import (
    get_detector_models_dir,
    get_edge_inference_service_name,
    get_oodd_model_dir,
    get_primary_edge_model_dir,
)
from app.core.speedmon import SpeedMonitor
from app.core.tensorrt_engines import ENGINE_FILES, EngineDelivery, EngineInfo, engine_build_key_on_disk
from app.core.utils import ModelInfoBase, ModelInfoWithBinary, parse_model_info
from app.profiling.context import get_current_span, get_current_tracer, trace_span

logger = logging.getLogger(__name__)

# Simple TTL cache for get_ready_inference_server checks to avoid having to re-check every time a request is processed.
# This will be process-specific, so each edge-endpoint worker will have its own cache instance.
ttl_cache = TTLCache(maxsize=128, ttl=5)
ttl_cache_lock = threading.Lock()  # TTLCache is not thread-safe and is hit from many probe/inference threads

MODEL_INTEGRITY_FILENAME = "model.integrity.json"


@dataclass(frozen=True)
class ModelUpdates:
    """Which of a detector's models got a new version in the model repository."""

    primary: bool = False
    oodd: bool = False

    def __bool__(self) -> bool:
        return self.primary or self.oodd


def verify_downloaded_buffer(model_info: ModelInfoBase, buffer: bytes | None) -> None:
    """Raise if cloud hash fields are missing or do not match the downloaded bytes."""
    if buffer is None or not isinstance(model_info, ModelInfoWithBinary):
        return
    expected_digest = model_info.payload_sha384
    expected_length = model_info.payload_length
    if expected_digest is None and expected_length is None:
        raise RuntimeError("Cloud omitted payload integrity fields from fetch-model-urls")
    if not expected_digest or expected_length is None:
        raise RuntimeError("Incomplete payload integrity fields from fetch-model-urls")
    if expected_length != len(buffer):
        raise RuntimeError(
            f"Downloaded model payload length mismatch: expected {expected_length} bytes, got {len(buffer)}"
        )
    actual = hashlib.sha384(buffer).hexdigest()
    if not hmac.compare_digest(actual, expected_digest):
        raise RuntimeError("Downloaded model payload hash mismatch")


@cached(ttl_cache, lock=ttl_cache_lock)
def get_ready_inference_server(inference_client_url: str) -> InferenceServer | None:
    """Return the server the inference pod behind `inference_client_url` runs, or None if it is not ready.

    After the configured server changes, a detector's pods keep running the other one until the model
    updater moves them over, one detector at a time. The configured server is probed first.
    """
    configured = configured_inference_server()
    for server in (configured, *(s for s in InferenceServer if s is not configured)):
        ready_url = f"http://{inference_client_url}{READINESS_PATHS[server]}"
        try:
            response = requests.get(ready_url, timeout=2)
        except requests.exceptions.RequestException as e:
            logger.warning(f"Failed to connect to {ready_url}: {e}")
            return None
        if response.status_code == status.HTTP_200_OK:
            return server
    return None


def is_edge_inference_ready(inference_client_url: str) -> bool:
    return get_ready_inference_server(inference_client_url) is not None


def _post_inference(
    inference_client_url: str, server: InferenceServer, image_bytes: bytes, content_type: str, trace_headers: dict
) -> requests.Response:
    inference_url = f"http://{inference_client_url}{INFER_PATHS[server]}"
    if server is InferenceServer.TRITON:
        body, headers = encode_triton_infer_request(image_bytes)
    else:
        body, headers = image_bytes, {"Content-Type": content_type}
    headers.update(trace_headers)
    logger.debug(f"Submitting image for inference to {inference_url}")
    return requests.post(inference_url, data=body, headers=headers)


def submit_image_for_inference(inference_client_url: str, image_bytes: bytes, content_type: str) -> dict:
    server = get_ready_inference_server(inference_client_url) or configured_inference_server()
    trace_headers = {}
    tracer = get_current_tracer()
    span = get_current_span()
    if tracer is not None and span is not None:
        # Consumed by the inference server's TracingMiddleware to create correlated child spans
        trace_headers = {"X-GL-Trace-Id": tracer.trace_id, "X-GL-Parent-Span-Id": span.span_id}
    try:
        response = _post_inference(inference_client_url, server, image_bytes, content_type, trace_headers)
        if response.status_code == status.HTTP_404_NOT_FOUND:
            # While a detector's deployment rolls from one server to the other, its Service routes to pods
            # of both, and each server answers 404 for the other's inference route.
            server = next(s for s in InferenceServer if s is not server)
            logger.info(f"Inference route not found at {inference_client_url}; retrying as {server.value}")
            response = _post_inference(inference_client_url, server, image_bytes, content_type, trace_headers)
        if response.status_code != status.HTTP_200_OK:
            logger.error(f"Inference server returned an error: {response.status_code} - {response.text}")
            raise RuntimeError(f"Inference server error: {response.status_code} - {response.text}")
        if server is InferenceServer.TRITON:
            return decode_triton_infer_response(response.content)
        return response.json()
    except requests.exceptions.RequestException as e:
        logger.error(f"Failed to connect to {inference_client_url}: {e}")
        raise RuntimeError("Failed to submit image for inference") from e


@trace_span
def _submit_primary_inference(inference_client_url: str, image_bytes: bytes, content_type: str) -> dict:
    """Wrapper around submit_image_for_inference for separate tracing of primary inference."""
    return submit_image_for_inference(inference_client_url, image_bytes, content_type)


@trace_span
def _submit_oodd_inference(inference_client_url: str, image_bytes: bytes, content_type: str) -> dict:
    """Wrapper around submit_image_for_inference for separate tracing of OODD inference."""
    return submit_image_for_inference(inference_client_url, image_bytes, content_type)


@trace_span
def get_inference_result(primary_response: dict, oodd_response: dict | None, mode: ModeEnum | None = None) -> str:
    """
    Get the final inference result from the primary and OODD responses. If the OODD response is None, we return the
    parsed primary response without confidence adjustment.
    """
    primary_num_classes = get_num_classes(primary_response)

    output_dict = parse_inference_response(primary_response, mode)
    logger.debug(f"Primary inference server response: {output_dict}.")

    if oodd_response is not None:
        oodd_output_dict = parse_inference_response(oodd_response, ModeEnum.BINARY)
        logger.debug(f"OODD inference server response: {oodd_output_dict}.")

        output_dict = adjust_confidence_with_oodd(output_dict, oodd_output_dict, mode, primary_num_classes)
        logger.debug(f"Combined (primary + OODD) inference result: {output_dict}.")

    return output_dict


def get_num_classes(response: dict) -> int:
    """
    Get the number of classes from the inference response dictionary.
    """
    multi_predictions: dict = response.get("multi_predictions", None)
    predictions: dict = response.get("predictions", None)
    if multi_predictions is not None and predictions is not None:
        raise ValueError("Got result with both multi_predictions and predictions.")
    if multi_predictions is not None:
        # multiclass or count case
        return len(multi_predictions["probabilities"][0])
    elif predictions is not None:
        # binary case
        return 2
    else:
        raise ValueError(
            "Can't get number of classes from inference response with neither predictions nor multi_predictions."
        )


def adjust_confidence_with_oodd(
    primary_output_dict: dict, oodd_output_dict: dict, mode: ModeEnum, num_classes: int
) -> dict:
    """
    Adjust the confidence of the primary result based on the OODD result.

    NOTE: This is a duplication of the cloud inference result OODD confidence adjustment logic. Changes should not be
    made here that bring this out of sync with the cloud OODD confidence adjustment logic. The cloud implementation for
    OODD confidence adjustment is found in detector_modes_logic, implemented separately for each detector mode.
    """

    if mode is ModeEnum.BOUNDING_BOX:
        min_confidence = 0
    else:
        min_confidence = 1 / num_classes

    oodd_confidence = oodd_output_dict["confidence"]
    oodd_label = oodd_output_dict["label"]
    primary_confidence = primary_output_dict["confidence"]
    if oodd_confidence is None or primary_confidence is None:
        logger.warning("Either the OODD or primary confidence is None, returning the primary result.")
        return primary_output_dict

    # 1.0 is the FAIL (outlier) class
    outlier_probability = oodd_confidence if oodd_label == 1 else 1 - oodd_confidence

    adjusted_confidence = (outlier_probability * min_confidence) + (1 - outlier_probability) * primary_confidence
    logger.debug(
        f"Adjusted confidence of the primary prediction with the OODD prediction. New confidence is {adjusted_confidence}."
    )

    adjusted_output_dict = primary_output_dict.copy()
    adjusted_output_dict["confidence"] = adjusted_confidence
    # Raw prediction data for troubleshooting purposes
    adjusted_output_dict["raw_primary_confidence"] = primary_output_dict["confidence"]
    adjusted_output_dict["raw_oodd_prediction"] = oodd_output_dict.copy()

    return adjusted_output_dict


def calculate_confidence_for_bounding_box_mode(multi_predictions: dict) -> float:
    """
    Calculate the confidence of a bounding box mode prediction.

    NOTE: This is a duplication of the bounding box mode cloud inference result confidence calculation logic. Changes
    should not be made here that bring this out of sync with the cloud logic. The cloud implementation of this is found
    in detector_modes_logic for bounding box mode.
    """
    rois = multi_predictions.get("rois", None)
    max_dropped_roi_scores = multi_predictions.get("max_dropped_roi_scores", None)

    has_predicted_rois = bool(rois and rois[0])
    has_dropped_roi_score = bool(max_dropped_roi_scores)
    max_dropped_roi_score = max_dropped_roi_scores[0] if has_dropped_roi_score else 0.0

    if not has_predicted_rois and max_dropped_roi_score == 0.0:
        return 0.0

    min_predicted_roi_score = min(rois[0], key=lambda roi: roi["score"])["score"] if has_predicted_rois else 1.0

    return min_predicted_roi_score * (1 - max_dropped_roi_score)


@trace_span
def parse_inference_response(response: dict, mode: ModeEnum) -> dict:
    if "predictions" not in response:
        logger.error(f"Invalid inference response: {response}")
        raise RuntimeError("Invalid inference response")

    # TODO: Clean up and make response parsing more robust.
    # Ideally we would leverage an autogenerated openapi client to handle this.
    #
    # Example response:
    # {
    #     "multi_predictions": None,  # Multiclass / Counting / Bounding Box results
    #     "predictions": {"confidences": [0.54], "labels": [0], "probabilities": [0.45], "scores": [-2.94]},  # Binary results
    #     "secondary_predictions": None,  # Text recognition and Obj detection results
    # }
    multi_predictions: dict | None = response.get("multi_predictions", None)
    predictions: dict | None = response.get("predictions", None)
    secondary_predictions: dict | None = response.get("secondary_predictions", None)

    if multi_predictions is not None and predictions is not None:
        raise ValueError("Got result with both multi_predictions and predictions.")
    if multi_predictions is not None:
        probabilities: list[float] = multi_predictions["probabilities"][0]
        max_prob_index = max(range(len(probabilities)), key=lambda i: probabilities[i])
        label: int = max_prob_index
        if mode == ModeEnum.BOUNDING_BOX:
            # Bounding box mode has a different method for calculating confidence based on roi scores instead of the
            # label probability.
            # TODO: This really shouldn't be duplicated on the edge, but as long as we're using MultiPredictions for
            # bounding box mode there isn't a much better way to do it. We don't store the confidence directly in
            # MultiPredictions, so we need to calculate it here.
            confidence: float = calculate_confidence_for_bounding_box_mode(multi_predictions)
        # Count or multiclass case
        else:
            confidence: float = max(probabilities)
    elif predictions is not None:
        # Binary case
        confidence: float = predictions["confidences"][0]
        label: int = predictions["labels"][0]
    else:
        raise ValueError("Got result with no multi_predictions or predictions.")

    rois: list[dict] | None = None
    text: str | None = None
    # Attempt to extract rois / text
    if secondary_predictions is not None:
        roi_predictions: dict[str, list[list[dict]]] | None = secondary_predictions.get("roi_predictions", None)
        text_predictions: list[str] | None = secondary_predictions.get("text_predictions", None)
        if roi_predictions is not None:
            rois = roi_predictions["rois"][0]
            for i, roi in enumerate(rois):
                geometry = roi["geometry"]
                # TODO add validation to calculate x and y automatically
                x = 0.5 * (geometry["left"] + geometry["right"])
                y = 0.5 * (geometry["top"] + geometry["bottom"])
                rois[i]["geometry"]["x"] = x
                rois[i]["geometry"]["y"] = y
        if text_predictions is not None:
            if len(text_predictions) > 1:
                raise ValueError("Got more than one text prediction. This should not happen.")
            text = text_predictions[0]

    output_dict = {"confidence": confidence, "label": label, "text": text, "rois": rois}

    return output_dict


class EdgeInferenceManager:
    INPUT_IMAGE_NAME = "image"
    MODEL_OUTPUTS = ["score", "confidence", "probability", "label"]
    INFERENCE_SERVER_URL = "inference-service:8000"
    MODEL_REPOSITORY = MODEL_REPOSITORY_PATH

    def __init__(
        self,
        verbose: bool = False,
        separate_oodd_inference: bool = True,
        engine_delivery: EngineDelivery | None = None,
    ) -> None:
        """Create the inference helper for this worker process. The model updater passes `engine_delivery` in
        tensorrt mode, so that primary model versions also get the detector's TensorRT engine once it's built."""
        self.verbose = verbose
        self.speedmon = SpeedMonitor()
        self.separate_oodd_inference = separate_oodd_inference
        self.engine_delivery = engine_delivery

    @trace_span
    def inference_is_available(self, detector_id: str) -> bool:
        """Check whether inference pods for this detector are ready to serve."""
        primary_url = get_edge_inference_service_name(detector_id) + ":8000"
        oodd_url = (
            get_edge_inference_service_name(detector_id, is_oodd=True) + ":8000"
            if self.separate_oodd_inference
            else None
        )

        ready = is_edge_inference_ready(primary_url) and (
            not self.separate_oodd_inference or is_edge_inference_ready(oodd_url)
        )
        if not ready:
            logger.debug(
                f"Edge inference server and/or OODD inference server is not ready. {primary_url=}, {oodd_url=}"
            )
            return False
        return True

    @trace_span
    def run_inference(self, detector_id: str, image_bytes: bytes, content_type: str, mode: ModeEnum) -> dict:
        """
        Submit an image to the inference server, route to a specific model, and return the results.
        Args:
            detector_id: ID of the detector on which to run local edge inference
            image_bytes: The serialized image to submit for inference
            content_type: The content type of the image
        Returns:
            Dictionary of inference results with keys:
                - "confidence": float — adjusted confidence when OODD is enabled, primary otherwise
                - "label": int
                - "rois": list[dict] | None — when the pipeline produces ROIs
                - "text": str | None — when the pipeline produces a text prediction
                - "raw_primary_confidence": float — only when OODD is enabled
                - "raw_oodd_prediction": dict — only when OODD is enabled
                - "mlb_key": str — primary MLB KSUID, when model_id.txt is readable
                - "oodd_mlb_key": str — OODD MLB KSUID, when OODD is enabled and readable
        """
        logger.info(f"Submitting image to edge inference service. {detector_id=}")
        start_time = time.perf_counter()

        primary_url = get_edge_inference_service_name(detector_id) + ":8000"
        if self.separate_oodd_inference:
            oodd_url = get_edge_inference_service_name(detector_id, is_oodd=True) + ":8000"
            with ThreadPoolExecutor(max_workers=2) as executor:
                if get_current_tracer() is not None:
                    ctx_primary = contextvars.copy_context()
                    ctx_oodd = contextvars.copy_context()
                    f_primary = executor.submit(
                        ctx_primary.run, _submit_primary_inference, primary_url, image_bytes, content_type
                    )
                    f_oodd = executor.submit(ctx_oodd.run, _submit_oodd_inference, oodd_url, image_bytes, content_type)
                else:
                    f_primary = executor.submit(submit_image_for_inference, primary_url, image_bytes, content_type)
                    f_oodd = executor.submit(submit_image_for_inference, oodd_url, image_bytes, content_type)
                response = f_primary.result()
                oodd_response = f_oodd.result()
        else:
            response = _submit_primary_inference(primary_url, image_bytes, content_type)
            oodd_response = None

        output_dict = get_inference_result(response, oodd_response, mode)

        # Stamp the currently-loaded MLB KSUIDs into the result so that
        # edge_result.mlb_key (and oodd_mlb_key when applicable) is persisted
        # on Posicheck.metadata.edge_result for cloud-vs-edge debugging.
        # Wrapped in try/except: stamping is purely diagnostic and must never
        # take down inference if the model_id.txt is missing or unreadable.
        try:
            primary_version = get_current_model_version(self.MODEL_REPOSITORY, detector_id)
            primary_dir = get_primary_edge_model_dir(self.MODEL_REPOSITORY, detector_id)
            if mlb_key := get_current_model_ksuid(primary_dir, primary_version):
                output_dict["mlb_key"] = mlb_key
            if self.separate_oodd_inference and oodd_response is not None:
                oodd_version = get_current_model_version(self.MODEL_REPOSITORY, detector_id, is_oodd=True)
                oodd_dir = get_oodd_model_dir(self.MODEL_REPOSITORY, detector_id)
                if oodd_mlb_key := get_current_model_ksuid(oodd_dir, oodd_version):
                    output_dict["oodd_mlb_key"] = oodd_mlb_key
        except Exception as e:
            logger.warning(f"Could not stamp MLB key into edge_result: {e}")

        elapsed_ms = (time.perf_counter() - start_time) * 1000
        self.speedmon.update(detector_id, elapsed_ms)
        fps = self.speedmon.average_fps(detector_id)

        logger.debug(f"Inference server response for request {detector_id=}: {output_dict}.")
        logger.info(f"Recent-average FPS for {detector_id=}: {fps:.2f}")
        return output_dict

    def update_models_if_available(self, detector_id: str) -> ModelUpdates:
        """
        Request a new model from Groundlight. If there is a new model available for primary or OODD
        inference, download it and write it to the model repository as a new version. With engine delivery,
        a primary model version also gets the detector's TensorRT engine once it is ready, and a ready engine
        that isn't on disk yet is itself a new primary version (with the same model.buf).

        Returns which models got a new version.
        """
        logger.debug(f"Checking if there are new models available for {detector_id}")

        edge_model_info, oodd_model_info = fetch_model_info(detector_id)

        primary_version = get_current_model_version(self.MODEL_REPOSITORY, detector_id)
        primary_edge_model_dir = get_primary_edge_model_dir(self.MODEL_REPOSITORY, detector_id)
        engine = self._ready_primary_engine(detector_id, edge_model_info, primary_edge_model_dir, primary_version)
        update_primary_model = should_update(
            edge_model_info,
            primary_edge_model_dir,
            primary_version,
            ready_engine_build_key=engine.build_key if engine else None,
        )

        if self.separate_oodd_inference:
            oodd_version = get_current_model_version(self.MODEL_REPOSITORY, detector_id, is_oodd=True)
            oodd_model_dir = get_oodd_model_dir(self.MODEL_REPOSITORY, detector_id)
            update_oodd_model = should_update(oodd_model_info, oodd_model_dir, oodd_version)
        else:
            update_oodd_model = False

        engine_dir = None
        try:
            if update_primary_model and engine is not None and self.engine_delivery is not None:
                os.makedirs(primary_edge_model_dir, exist_ok=True)
                engine_dir = self.engine_delivery.download(engine, primary_edge_model_dir)
                if engine_dir is None and binary_on_disk(edge_model_info, primary_edge_model_dir, primary_version):
                    # The engine was the only thing new for the primary model.
                    update_primary_model = False

            if not update_primary_model and not update_oodd_model:
                logger.debug(f"No new models available for {detector_id}")
                return ModelUpdates()

            logger.info(f"At least one new model is available for {detector_id}, saving models to repository.")
            edge_model_buffer = None
            if update_primary_model:
                edge_model_buffer = reusable_model_buffer(
                    edge_model_info, primary_edge_model_dir, primary_version
                ) or get_model_buffer(edge_model_info)
            save_models_to_repository(
                detector_id=detector_id,
                edge_model_buffer=edge_model_buffer,
                edge_model_info=edge_model_info if update_primary_model else None,
                oodd_model_buffer=get_model_buffer(oodd_model_info) if update_oodd_model else None,
                oodd_model_info=oodd_model_info if update_oodd_model else None,
                repository_root=self.MODEL_REPOSITORY,
                edge_engine_dir=engine_dir if update_primary_model else None,
            )
        finally:
            if engine_dir is not None:
                shutil.rmtree(engine_dir, ignore_errors=True)
        return ModelUpdates(primary=update_primary_model, oodd=update_oodd_model)

    def _ready_primary_engine(
        self, detector_id: str, model_info: ModelInfoBase, model_dir: str, version: Optional[int]
    ) -> EngineInfo | None:
        """The detector's TensorRT engine build, once it's ready to download for this device. Never raises.

        The engine already staged for this binary (if any) is passed along, so a detector that has its engine isn't
        polled on every refresh cycle.
        """
        if self.engine_delivery is None or not isinstance(model_info, ModelInfoWithBinary):
            return None
        try:
            current_engine_build_key = None
            if version is not None and binary_on_disk(model_info, model_dir, version):
                current_engine_build_key = engine_build_key_on_disk(os.path.join(model_dir, str(version)))
            if current_engine_build_key is None:
                return self.engine_delivery.ready_engine(detector_id, model_info.model_binary_id)
            return self.engine_delivery.ready_engine(
                detector_id, model_info.model_binary_id, current_engine_build_key=current_engine_build_key
            )
        except Exception:
            logger.error(f"Checking the TensorRT engine for {detector_id} failed", exc_info=True)
            return None

    @trace_span
    def try_reserve_escalation(self, detector_id: str, edge_config: EdgeEndpointConfig) -> bool:
        """Reserve the next cloud escalation when this detector's cooldown has elapsed.

        The interval comes from the detector's config, or the EdgeEndpointConfig default when the
        detector has none. Every worker shares the timestamp.

        Args:
            detector_id: ID of the detector to check
            edge_config: The active edge endpoint configuration.
        Returns:
            True if the shared escalation timestamp was written and the caller may escalate,
              False when the last reservation is still inside `min_time_between_escalations`.
        """
        det_config = EdgeConfigManager.detector_config(edge_config, detector_id)
        min_time_between_escalations = (
            det_config.min_time_between_escalations if det_config else InferenceConfig().min_time_between_escalations
        )
        return reserve_escalation_if_cooldown_elapsed(detector_id, min_time_between_escalations)


def fetch_model_info(detector_id: str) -> tuple[ModelInfoBase, ModelInfoBase]:
    """Fetch model info for primary and OODD models via the device client's EdgeApi."""
    logger.debug(f"Fetching model info for {detector_id}")

    try:
        edge_api = EdgeApi(groundlight_client().api_client)
        # Generated EdgeModelInfo requires model_binary_id: str, but cloud returns null for
        # no-binary detectors. Skip return-type checks; parse_model_info handles that case.
        obj = edge_api.get_model_urls(
            detector_id,
            _request_timeout=10,
            _check_return_type=False,
        )
        return parse_model_info(obj.to_dict())
    except ApiException as e:
        exception_string = f"Failed to fetch model info for detector '{detector_id}'."
        body = e.body
        if isinstance(body, (bytes, bytearray)):
            body = body.decode("utf-8", errors="replace")
        if body:
            exception_string = f"{exception_string} Received error: {body}"
        raise HTTPException(status_code=e.status or status.HTTP_502_BAD_GATEWAY, detail=exception_string) from e


def get_model_buffer(model_info: ModelInfoBase) -> bytes | None:
    """Download the model binary if present and reject it when the cloud digest does not match."""
    if isinstance(model_info, ModelInfoWithBinary):
        logger.info(f"New model binary available ({model_info.model_binary_id}), attempting to update model.")
        model_buffer = get_object_using_presigned_url(model_info.model_binary_url)
        verify_downloaded_buffer(model_info, model_buffer)
    else:
        logger.info("Got a pipeline config but no model binary, attempting to update model.")
        model_buffer = None

    return model_buffer


def binary_on_disk(model_info: ModelInfoBase, model_dir: str, version: Optional[int]) -> bool:
    """Whether the current model version already holds `model_info`'s binary."""
    return (
        version is not None
        and isinstance(model_info, ModelInfoWithBinary)
        and get_current_model_ksuid(model_dir, version) == model_info.model_binary_id
    )


def reusable_model_buffer(model_info: ModelInfoBase, model_dir: str, version: Optional[int]) -> bytes | None:
    """The current version's model.buf, when it is `model_info`'s binary and still matches the cloud digest."""
    if not isinstance(model_info, ModelInfoWithBinary) or not binary_on_disk(model_info, model_dir, version):
        return None
    try:
        with open(os.path.join(model_dir, str(version), "model.buf"), "rb") as f:
            buffer = f.read()
        verify_downloaded_buffer(model_info, buffer)
    except (OSError, RuntimeError) as e:
        logger.warning(f"Downloading {model_info.model_binary_id} again instead of reusing version {version}: {e}")
        return None
    return buffer


def get_object_using_presigned_url(presigned_url: str) -> bytes:
    response = requests.get(presigned_url, timeout=10)
    if response.status_code == status.HTTP_200_OK:
        return response.content
    else:
        raise HTTPException(status_code=response.status_code, detail=f"Failed to retrieve data from {presigned_url}.")


def save_models_to_repository(
    detector_id: str,
    edge_model_buffer: Optional[bytes],
    edge_model_info: Optional[ModelInfoBase],
    oodd_model_buffer: Optional[bytes],
    oodd_model_info: Optional[ModelInfoBase],
    repository_root: str,
    edge_engine_dir: Optional[str] = None,
) -> None:
    """
    Make new version-directory for the model and save the new version of the model and pipeline config to it.
    `edge_engine_dir` holds a verified TensorRT engine's files (see app.core.tensorrt_engines.ENGINE_FILES), which
    are moved into the new primary version.
    Old model repository directory structure:
    ```
    <model-repository-path>/
        <model-name>/
            <version>/
                <model-definition-files (e.g. model.buf, pipeline_config.yaml, etc)>
    ```

    New model repository directory structure:
    ```
    <model-repository-path>/
        <detector-id (formerly referred to as model-name)>/
            <primary>/
                <version>/
                    <model-definition-files (e.g. model.buf, pipeline_config.yaml, etc)>
            <oodd>/
                <version>/
                    <model-definition-files (e.g. model.buf, pipeline_config.yaml, etc)>
    ```
    """
    if edge_model_info:
        edge_model_dir = get_primary_edge_model_dir(repository_root, detector_id)
        os.makedirs(edge_model_dir, exist_ok=True)
        old_primary_model_version = get_current_model_version(repository_root, detector_id)
        new_primary_model_version = 1 if old_primary_model_version is None else old_primary_model_version + 1
        save_model_to_repository(
            edge_model_buffer, edge_model_info, edge_model_dir, new_primary_model_version, engine_dir=edge_engine_dir
        )

    if oodd_model_info:
        oodd_model_dir = get_oodd_model_dir(repository_root, detector_id)
        os.makedirs(oodd_model_dir, exist_ok=True)
        old_oodd_model_version = get_current_model_version(repository_root, detector_id, is_oodd=True)
        new_oodd_model_version = 1 if old_oodd_model_version is None else old_oodd_model_version + 1
        save_model_to_repository(oodd_model_buffer, oodd_model_info, oodd_model_dir, new_oodd_model_version)


def save_model_to_repository(
    model_buffer: bytes,
    model_info: ModelInfoBase,
    model_dir: str,
    model_version: int,
    engine_dir: Optional[str] = None,
) -> None:
    """Write a model version directory atomically, including the integrity sidecar and, from `engine_dir` (on the
    same filesystem), a TensorRT engine's files."""
    dest_dir = os.path.join(model_dir, str(model_version))
    if os.path.exists(dest_dir):
        raise RuntimeError(f"Model version directory already exists: {dest_dir}")
    staging_dir = os.path.join(model_dir, f".tmp-{model_version}-{os.getpid()}-{uuid.uuid4().hex[:8]}")
    os.makedirs(staging_dir)

    try:
        if model_buffer:
            with open(os.path.join(staging_dir, "model.buf"), "wb") as f:
                f.write(model_buffer)

        safe_loaded = yaml.safe_load(model_info.pipeline_config)
        with open(os.path.join(staging_dir, "pipeline_config.yaml"), "w") as f:
            if isinstance(safe_loaded, (dict, list)):
                yaml.safe_dump(safe_loaded, f, sort_keys=False, allow_unicode=True)
            else:
                f.write(model_info.pipeline_config)  # avoids the YAML document end marker for strings (...)
        with open(os.path.join(staging_dir, "predictor_metadata.json"), "w") as f:
            f.write(model_info.predictor_metadata)

        if isinstance(model_info, ModelInfoWithBinary):
            with open(os.path.join(staging_dir, "model_id.txt"), "w") as f:
                f.write(model_info.model_binary_id)
            if model_info.payload_sha384 and model_info.payload_length is not None:
                with open(os.path.join(staging_dir, MODEL_INTEGRITY_FILENAME), "w") as f:
                    json.dump(
                        {
                            "payload_sha384": model_info.payload_sha384,
                            "payload_length": model_info.payload_length,
                        },
                        f,
                    )

        if engine_dir is not None:
            for name in ENGINE_FILES:
                os.replace(os.path.join(engine_dir, name), os.path.join(staging_dir, name))

        os.rename(staging_dir, dest_dir)
    except Exception:
        if os.path.exists(staging_dir):
            shutil.rmtree(staging_dir)
        raise

    logger.info(
        f"Wrote new model version {model_version} to {model_dir}"
        + (f" with model binary id {model_info.model_binary_id}" if isinstance(model_info, ModelInfoWithBinary) else "")
        + (f" and TensorRT engine build {engine_build_key_on_disk(dest_dir)}" if engine_dir is not None else "")
    )


def should_update(
    model_info: ModelInfoBase,
    model_dir: str,
    version: Optional[int],
    ready_engine_build_key: Optional[str] = None,
) -> bool:
    """Determines if the model needs to be updated based on the received and current model info. With
    `ready_engine_build_key` (a TensorRT engine ready to download for the binary), the current version also needs
    that engine on disk."""
    if version is None:
        logger.info(f"No current model version found in {model_dir}, updating model")
        return True

    if isinstance(model_info, ModelInfoWithBinary):
        edge_binary_ksuid = get_current_model_ksuid(model_dir, version)
        if edge_binary_ksuid and model_info.model_binary_id == edge_binary_ksuid:
            if ready_engine_build_key is not None:
                on_disk = engine_build_key_on_disk(os.path.join(model_dir, str(version)))
                if on_disk != ready_engine_build_key:
                    logger.info(
                        f"TensorRT engine build {ready_engine_build_key} is ready for {model_info.model_binary_id} "
                        f"in {model_dir} (on disk: {on_disk}), updating model"
                    )
                    return True
            logger.debug(
                f"The edge binary in {model_dir} is the same as the cloud binary ({model_info.model_binary_id}), no update needed."
            )
            return False
        else:
            logger.info(
                f"The model in {model_dir} needs to be updated: edge binary={edge_binary_ksuid}, cloud binary={model_info.model_binary_id}"
            )
            return True
    else:
        current_pipeline_config = get_current_pipeline_config(model_dir, version)
        if current_pipeline_config and current_pipeline_config == yaml.safe_load(model_info.pipeline_config):
            logger.debug(f"The pipeline_config in {model_dir} matches the cloud pipeline_config, no update needed.")
            return False
        else:
            logger.info(f"The model in {model_dir} needs to be updated: no binary, pipeline config differs")
            return True


def get_current_model_version(repository_root: str, detector_id: str, is_oodd: bool = False) -> Optional[int]:
    """Edge inference server model_repositories contain model versions in subdirectories. These subdirectories
    are named with integers. This function returns the highest integer in the model repository directory.
    """
    logger.debug(f"Checking for current model versions for {detector_id} with is_oodd={is_oodd}")
    model_dir = (
        get_oodd_model_dir(repository_root, detector_id)
        if is_oodd
        else get_primary_edge_model_dir(repository_root, detector_id)
    )

    # If the model directory doesn't exist, we'll update the model
    model_version = None

    if os.path.exists(model_dir):
        model_versions = get_all_model_versions(model_dir)
        model_version = max(model_versions) if model_versions else None

    return model_version


def get_all_model_versions(model_dir: str) -> list:
    """Edge inference server model_repositories contain model versions in subdirectories.
    Return all such version numbers.
    """
    if not os.path.exists(model_dir):
        return []
    # explicitly exclude primary and oodd directories so we can search for the latest version in the old or new model
    # repository format
    model_versions = [
        int(d) for d in os.listdir(model_dir) if os.path.isdir(os.path.join(model_dir, d)) and d.isdigit()
    ]
    return model_versions


def get_current_model_ksuid(model_dir: str, model_version: int) -> Optional[str]:
    """Read the model_id.txt file in the current model version directory,
    which contains the KSUID of the model binary (if available).
    """
    id_file = os.path.join(model_dir, str(model_version), "model_id.txt")
    if os.path.exists(id_file):
        with open(id_file, "r") as f:
            return f.read()
    else:
        logger.debug(f"No existing model_id.txt file found in {os.path.join(model_dir, str(model_version))}")
        return None


def get_current_pipeline_config(model_dir: str, model_version: int) -> dict | None:
    """Read the pipeline_config.yaml file in the current model version directory."""
    config_file = os.path.join(model_dir, str(model_version), "pipeline_config.yaml")
    if os.path.exists(config_file):
        with open(config_file, "r") as f:
            return yaml.safe_load(f)
    else:
        logger.warning(f"No existing pipeline_config.yaml file found in {os.path.join(model_dir, str(model_version))}")
        return None


def get_predictor_metadata(model_dir: str, model_version: int) -> dict | None:
    """Read the predictor_metadata.json file in the current model version directory and return the result as a dictionary."""
    metadata_file = os.path.join(model_dir, str(model_version), "predictor_metadata.json")
    if not os.path.exists(metadata_file):
        logger.warning(
            f"No existing predictor_metadata.json file found in {os.path.join(model_dir, str(model_version))}"
        )
        return None

    try:
        with open(metadata_file, "r") as f:
            return json.load(f)
    except json.JSONDecodeError as exc:
        logger.error(f"Failed to parse predictor metadata at {metadata_file}: {exc}")
        return None


def create_file_from_template(template_values: dict, destination: str, template: str) -> None:
    """
    This is a helper function to create a file from a Jinja2 template. In your template file,
    place template values in {{ template_value }} blocks. Then pass in a dictionary mapping template
    keys to values. The template will be filled with the values and written to the destination file.

    See https://jinja.palletsprojects.com/en/3.1.x/templates/ for more information on Jinja2 templates.
    """
    # Step 1: Read the template file
    with open(template, "r") as template_file:
        template_content = template_file.read()

    # Step 2: Substitute placeholders with actual values
    template = Template(template_content)
    filled_content = template.render(**template_values)

    # Step 3: Write the filled content to a new file
    os.makedirs(os.path.dirname(destination), exist_ok=True)
    with open(destination, "w") as output_file:
        output_file.write(filled_content)


def delete_old_model_versions(detector_id: str, repository_root: str, num_to_keep: int = 2) -> None:
    """Recursively delete all but the latest model versions"""
    detector_models_dir = get_detector_models_dir(repository_root, detector_id)
    primary_edge_model_dir = get_primary_edge_model_dir(repository_root, detector_id)
    oodd_model_dir = get_oodd_model_dir(repository_root, detector_id)

    # We will delete all model versions in the old model repository format
    old_dir_model_versions = get_all_model_versions(detector_models_dir)
    if len(old_dir_model_versions) > 0:
        logger.info(f"Deleting all model versions in the old model repository format for {detector_id}")

        for v in old_dir_model_versions:
            delete_model_version(detector_models_dir, v)

    # We will also delete all but the latest num_to_keep model versions in the new model repository format
    primary_model_versions = get_all_model_versions(primary_edge_model_dir)
    oodd_model_versions = get_all_model_versions(oodd_model_dir)
    primary_model_versions = sorted(primary_model_versions)
    oodd_model_versions = sorted(oodd_model_versions)

    primary_versions_to_delete = (
        primary_model_versions[:-num_to_keep] if len(primary_model_versions) > num_to_keep else []
    )
    oodd_versions_to_delete = oodd_model_versions[:-num_to_keep] if len(oodd_model_versions) > num_to_keep else []

    logger.info(f"Deleting {len(primary_versions_to_delete)} old primary edge model version(s) for {detector_id}")
    for v in primary_versions_to_delete:
        delete_model_version(primary_edge_model_dir, v)

    logger.info(f"Deleting {len(oodd_versions_to_delete)} old OODD model version(s) for {detector_id}")
    for v in oodd_versions_to_delete:
        delete_model_version(oodd_model_dir, v)


def delete_model_version(model_dir: str, model_version: int) -> None:
    """Recursively delete directory model_dir/model_version"""
    model_version_dir = os.path.join(model_dir, str(model_version))
    logger.info(f"Deleting model version {model_version} for {model_dir}")
    if os.path.exists(model_version_dir):
        shutil.rmtree(model_version_dir)
