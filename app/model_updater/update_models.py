import logging
import os
import time

from app.core.database import DatabaseManager
from app.core.edge_config_manager import EdgeConfigManager
from app.core.edge_inference import EdgeInferenceManager, delete_old_model_versions
from app.core.kubernetes_management import InferenceDeploymentManager
from app.core.naming import get_edge_inference_deployment_name, get_edge_inference_model_name
from app.core.tensorrt_engines import EngineDelivery
from app.model_updater.prune import (
    prune_unconfigured_inference_resources,
    pruning_enabled,
    wait_for_startup_reconciliation,
)

LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
logging.basicConfig(
    level=LOG_LEVEL, format="%(asctime)s.%(msecs)03d %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S"
)
logger = logging.getLogger(__name__)

TEN_MINUTES = 60 * 10
POD_DELETION_TIMEOUT_SECONDS = 60 * 3
STARTUP_RECONCILE_TIMEOUT_S = 60 * 5
# Max seconds to wait for a single inference-pod rollout to become Ready before giving up
# and letting the for-loop move on. Must comfortably exceed realistic cold-load time on the
# slowest link the device must support; otherwise the next outer-loop pass can stack a
# second rollout on top of the still-loading first one (memory doubles → eviction cascade).
ROLLOUT_READY_TIMEOUT_S = int(os.environ.get("ROLLOUT_READY_TIMEOUT_S", 60 * 30))
DETECTOR_CONFIG_CHANGE_POLL_INTERVAL_S = 2.0

USE_MINIMAL_IMAGE = os.environ.get("USE_MINIMAL_IMAGE", "false") == "true"


def sleep_forever(message: str | None = None):
    while True:
        logger.info(message)
        time.sleep(TEN_MINUTES)


def _detector_config_changed(db_manager: DatabaseManager, baseline: set[str]) -> bool:
    """Return True if detectors have been added, removed, or marked for deletion since baseline was taken."""
    return bool(db_manager.get_pending_deletions()) or db_manager.get_active_detector_ids() != baseline


def _wait_for_next_cycle(
    db_manager: DatabaseManager,
    wait: float,
    refresh_rate: float,
    baseline_detectors: set[str],
) -> None:
    """Sleep for up to `wait` seconds, returning early if detector config or refresh_rate changes."""
    deadline = time.time() + wait
    while time.time() < deadline:
        if _detector_config_changed(db_manager, baseline_detectors):
            logger.info("Detector configuration changed; restarting inference model update loop.")
            return
        current_refresh_rate = EdgeConfigManager.active().global_config.refresh_rate
        if current_refresh_rate != refresh_rate:
            logger.info(
                f"refresh_rate changed from {refresh_rate} to {current_refresh_rate}; restarting inference model update loop."
            )
            return
        time_remaining = deadline - time.time()
        sleep_duration = min(DETECTOR_CONFIG_CHANGE_POLL_INTERVAL_S, max(0.0, time_remaining))
        time.sleep(sleep_duration)


def _prune_unconfigured_inference_resources(
    deployment_manager: InferenceDeploymentManager,
    db_manager: DatabaseManager,
    separate_oodd_inference: bool,
) -> None:
    """Delete inference pods for detectors missing from the active edge config. Never raises."""
    try:
        prune_unconfigured_inference_resources(
            deployment_manager=deployment_manager,
            db_manager=db_manager,
            separate_oodd_inference=separate_oodd_inference,
            timeout_s=POD_DELETION_TIMEOUT_SECONDS,
        )
    except Exception:
        logger.error("Failed to prune inference deployments for unconfigured detectors", exc_info=True)


def _start_rollout(
    detector_id: str,
    deployment_manager: InferenceDeploymentManager,
    primary: bool,
    oodd: bool,
    rerender: bool,
) -> None:
    """Start rolling out a detector's inference deployments: re-render their pod templates, or patch in a new model."""
    if rerender:
        logger.info(f"Moving inference deployment(s) for {detector_id} to the configured pod template")
        start = deployment_manager.rerender_inference_deployment
    else:
        # Update inference deployment and rollout a new pod
        logger.info(f"Updating inference deployment for {detector_id}")
        start = deployment_manager.update_inference_deployment
    if primary:
        start(detector_id=detector_id)
    if oodd:
        start(detector_id=detector_id, is_oodd=True)


def _check_new_models_and_inference_deployments(
    detector_id: str,
    edge_inference_manager: EdgeInferenceManager,
    deployment_manager: InferenceDeploymentManager,
    db_manager: DatabaseManager,
    separate_oodd_inference: bool,
) -> None:
    """
    Check if there are new models available for the detector_id. If so, update the inference deployment
    to reflect the new state. This is also the entrypoint for creating a new inference deployment
    and updating the database record for the detector_id (i.e., setting deployment_created to True
    when we have successfully rolled out the inference deployment).

    :param detector_id: the detector_id for which we are checking for new models and inference deployments.
    :param edge_inference_manager: the edge inference manager object.
    :param deployment_manager: the inference deployment manager object.
    :param db_manager: the database manager object.
    :param separate_oodd_inference: whether or not to run inference separately for an OODD model
    """
    # Download and write new model to model repo on disk
    new_models = edge_inference_manager.update_models_if_available(detector_id=detector_id)

    edge_deployment_name = get_edge_inference_deployment_name(detector_id)
    oodd_deployment_name = get_edge_inference_deployment_name(detector_id, is_oodd=True)

    edge_deployment = deployment_manager.get_inference_deployment(deployment_name=edge_deployment_name)
    deployment_created = False
    if edge_deployment is None:
        logger.info(f"Creating a new edge inference deployment for {detector_id}")
        deployment_manager.create_inference_deployment(detector_id=detector_id)
        deployment_created = True

    oodd_deployment = None
    if separate_oodd_inference:
        oodd_deployment = deployment_manager.get_inference_deployment(deployment_name=oodd_deployment_name)
        if oodd_deployment is None:
            logger.info(f"Creating a new oodd inference deployment for {detector_id}")
            deployment_manager.create_inference_deployment(detector_id=detector_id, is_oodd=True)
            deployment_created = True

    # Model rollouts only patch an existing deployment, so after a Helm upgrade changes the inference pod template
    # (for example `inferenceServer`, `gpuSharing`, `inferenceTag` or `inferenceDeployment.workers`), a detector's
    # deployments keep the pod template they were created with until they are moved here. Moving them re-renders
    # their pod templates, which also rolls out any new model.
    rerender = any(
        deployment is not None and deployment_manager.pod_template_is_outdated(deployment)
        for deployment in (edge_deployment, oodd_deployment)
    )

    # A model version saved in an earlier cycle that never rolled out (the primary version is committed before the
    # OODD save, which can fail) leaves the deployment's model-version annotation behind the repository.
    primary_behind = edge_deployment is not None and deployment_manager.model_version_is_behind(
        edge_deployment, detector_id
    )
    oodd_behind = oodd_deployment is not None and deployment_manager.model_version_is_behind(
        oodd_deployment, detector_id, is_oodd=True
    )

    # Re-rendering moves both deployments; a new model version restarts only the deployment that serves it.
    roll_primary = rerender or new_models.primary or primary_behind
    roll_oodd = separate_oodd_inference and (rerender or new_models.oodd or oodd_behind)

    # Only need to roll out the deployment if there is a new model or a template change and the deployment wasn't
    # just created. Attempting to update a recently created deployment can result in a Kubernetes 409 exception,
    # so it's best to avoid this. During start up this step will be skipped because deployment_created = True,
    # which has the nice effect that inference pods will all come online right away, thus saving time. Subsequent
    # rollouts will become single-threaded in order to manage memory/CPU more wisely.
    if (roll_primary or roll_oodd) and not deployment_created:
        rolling = [
            name for name, roll in ((edge_deployment_name, roll_primary), (oodd_deployment_name, roll_oodd)) if roll
        ]
        deployment_names = " and ".join(rolling)
        _start_rollout(
            detector_id=detector_id,
            deployment_manager=deployment_manager,
            primary=roll_primary,
            oodd=roll_oodd,
            rerender=rerender,
        )

        # Poll until the deployment rollout begins
        # There is a slight delay between `update_inference_deployment` and Kubernetes actually starting the rollout, so it's important to wait for this
        logger.info(f"Waiting for inference deployment(s) ({deployment_names}) to start")
        rollout_start_timeout = 10
        poll_start = time.time()
        while any(deployment_manager.is_inference_deployment_rollout_complete(deployment_name=n) for n in rolling):
            time.sleep(0.5)
            if time.time() - poll_start > rollout_start_timeout:
                raise TimeoutError(f"Inference deployment(s) ({deployment_names}) did not start within time limit")

        # Poll until the rollout completes
        logger.info(f"Waiting for inference deployment(s) ({deployment_names}) to complete")
        poll_start = time.time()
        while not all(deployment_manager.is_inference_deployment_rollout_complete(deployment_name=n) for n in rolling):
            time.sleep(5)
            if time.time() - poll_start > ROLLOUT_READY_TIMEOUT_S:
                raise TimeoutError(
                    f"Inference deployment(s) ({deployment_names}) are not ready within "
                    f"{ROLLOUT_READY_TIMEOUT_S}s time limit"
                )

        # Now that we have successfully rolled out new model versions, we can clean up our model repository a bit.
        # To be a bit conservative, we keep the current model version as well as the version before that. Older
        # versions of the model for the current detector_id will be removed from disk.
        if new_models or primary_behind or oodd_behind:
            logger.info(f"Cleaning up old model versions for {detector_id}")
            delete_old_model_versions(
                detector_id, repository_root=edge_inference_manager.MODEL_REPOSITORY, num_to_keep=2
            )

    if deployment_manager.is_inference_deployment_rollout_complete(deployment_name=edge_deployment_name) and (
        not separate_oodd_inference
        or deployment_manager.is_inference_deployment_rollout_complete(deployment_name=oodd_deployment_name)
    ):
        # Database transaction to update the deployment_created field for the detector_id
        # At this time, we are sure that the deployment for the detector has been successfully created and rolled out.

        primary_model_name = get_edge_inference_model_name(detector_id)
        db_manager.update_inference_deployment_record(
            model_name=primary_model_name,
            fields_to_update={"deployment_created": True, "deployment_name": edge_deployment_name},
        )
        if separate_oodd_inference:
            oodd_model_name = get_edge_inference_model_name(detector_id, is_oodd=True)
            db_manager.update_inference_deployment_record(
                model_name=oodd_model_name,
                fields_to_update={"deployment_created": True, "deployment_name": oodd_deployment_name},
            )


def manage_update_models(
    edge_inference_manager: EdgeInferenceManager,
    deployment_manager: InferenceDeploymentManager,
    db_manager: DatabaseManager,
    separate_oodd_inference: bool,
) -> None:
    """
    Periodically update inference models for detectors.

    -  For existing inference deployments, if a new model is available (i.e., it was fetched
      successfully from the edge-api/v1/fetch-model-urls endpoint), then we will rollout a new
      pod with the new model. If a new model is not available, then we will do nothing.

    - We will also look for new detectors that need to be deployed. These are expected to be
      found in the database. Found detectors will be added to the queue of detectors that need
      an inference deployment.

    NOTE: The periodicity of this task is controlled by refresh_rate in the active edge config
    file. The value is re-read each cycle so it can be changed at runtime.

    :param edge_inference_manager: the edge inference manager object.
    :param deployment_manager: the inference deployment manager object.
    :param db_manager: the database manager object.
    :param separate_oodd_inference: whether to run inference separately for an OODD model.
    """
    deploy_detector_level_inference = bool(int(os.environ.get("DEPLOY_DETECTOR_LEVEL_INFERENCE", 0)))
    if not deploy_detector_level_inference:
        sleep_forever("Edge inference is disabled globally... sleeping forever.")
        return

    # The first pass must not act on the DB from before this pod started.
    wait_for_startup_reconciliation(db_manager, timeout_s=STARTUP_RECONCILE_TIMEOUT_S)
    while True:
        # Prune and process pending deletions before any creation, freeing up resources before creating new pods
        _prune_unconfigured_inference_resources(deployment_manager, db_manager, separate_oodd_inference)
        pending_deletions = frozenset(db_manager.get_pending_deletions())
        if pending_deletions:
            logger.info(f"Processing deletion of {len(pending_deletions)} detector(s): {pending_deletions}")
            for detector_id in pending_deletions:
                deployment_manager.delete_inference_deployment(detector_id)
                if separate_oodd_inference:
                    deployment_manager.delete_inference_deployment(detector_id, is_oodd=True)

            # Poll until all pods are fully terminated
            poll_start = time.time()
            all_gone = False
            while time.time() - poll_start < POD_DELETION_TIMEOUT_SECONDS:
                all_gone = all(
                    deployment_manager.is_inference_deployment_fully_deleted(did)
                    and (
                        not separate_oodd_inference
                        or deployment_manager.is_inference_deployment_fully_deleted(did, is_oodd=True)
                    )
                    for did in pending_deletions
                )
                if all_gone:
                    break
                time.sleep(5)

            if all_gone:
                for detector_id in pending_deletions:
                    db_manager.delete_inference_deployment_records(detector_id)
                logger.info(f"Finished deleting {len(pending_deletions)} detector(s) from DB.")
            else:
                logger.error(f"Timed out waiting for detector pods to terminate: {pending_deletions}. ")

        # Check for model updates and apply model updates
        start = time.time()
        detector_config_baseline = db_manager.get_active_detector_ids()
        deployed_records = db_manager.get_inference_deployment_records(pending_deletion=False)
        deployed_detector_ids = {r.detector_id for r in deployed_records}
        logger.debug(f"Starting model update check for {len(deployed_detector_ids)} detector(s).")
        for detector_id in deployed_detector_ids:
            try:
                logger.debug(f"Checking new models and inference deployments for detector_id: {detector_id}")
                _check_new_models_and_inference_deployments(
                    detector_id=detector_id,
                    edge_inference_manager=edge_inference_manager,
                    deployment_manager=deployment_manager,
                    db_manager=db_manager,
                    separate_oodd_inference=separate_oodd_inference,
                )
                logger.debug(f"Successfully updated model for detector_id: {detector_id}")
            except Exception as e:
                logger.info(f"Failed to update model for detector_id: {detector_id}. Error: {e}", exc_info=True)
            if _detector_config_changed(db_manager, detector_config_baseline):
                break

        # Calculate time to wait
        elapsed_s = time.time() - start
        refresh_rate = EdgeConfigManager.active().global_config.refresh_rate
        logger.debug(f"Model update check completed in {elapsed_s:.2f} seconds.")
        wait = max(0.0, refresh_rate - elapsed_s)
        _wait_for_next_cycle(db_manager, wait, refresh_rate, detector_config_baseline)

        # Update the status of the inference deployments in the database
        deployment_records = db_manager.get_inference_deployment_records()
        deployed_detector_ids = set(record.detector_id for record in deployment_records)
        for detector_id in deployed_detector_ids:
            primary_deployment_name = get_edge_inference_deployment_name(detector_id)
            primary_deployment_created = (
                deployment_manager.get_inference_deployment(primary_deployment_name) is not None
            )
            db_manager.update_inference_deployment_record(
                model_name=get_edge_inference_model_name(detector_id, is_oodd=False),
                fields_to_update={"deployment_created": primary_deployment_created},
            )

            if separate_oodd_inference:
                oodd_deployment_name = get_edge_inference_deployment_name(detector_id, is_oodd=True)
                oodd_deployment_created = deployment_manager.get_inference_deployment(oodd_deployment_name) is not None
                db_manager.update_inference_deployment_record(
                    model_name=get_edge_inference_model_name(detector_id, is_oodd=True),
                    fields_to_update={"deployment_created": oodd_deployment_created},
                )


if __name__ == "__main__":
    logger.info("Starting model updater.")

    logger.info("Creating edge inference manager, deployment manager, and database manager.")
    edge_inference_manager = EdgeInferenceManager(verbose=True, engine_delivery=EngineDelivery.from_env())
    deployment_manager = InferenceDeploymentManager()
    logger.info(
        f"Pruning inference deployments for detectors missing from the active edge config is "
        f"{'enabled' if pruning_enabled() else 'disabled'} in namespace {deployment_manager.namespace}."
    )

    # We will delegate creation of database tables to the edge-endpoint container.
    # So here we don't run a task to create the tables if they don't already exist.
    db_manager = DatabaseManager()

    manage_update_models(
        edge_inference_manager=edge_inference_manager,
        deployment_manager=deployment_manager,
        db_manager=db_manager,
        separate_oodd_inference=not USE_MINIMAL_IMAGE,
    )
