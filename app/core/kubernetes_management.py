import hashlib
import json
import logging
import os
from datetime import datetime

import yaml
from fastapi import status
from kubernetes import client as kube_client
from kubernetes import config
from kubernetes.client import V1Deployment, V1Service

from .edge_inference import get_current_model_version
from .file_paths import INFERENCE_DEPLOYMENT_TEMPLATE_PATH, KUBERNETES_NAMESPACE_PATH, MODEL_REPOSITORY_PATH
from .gpu_placement import GPU_PLACEMENT_ANNOTATION, GpuPlacement, configured_gpu_placement
from .gpu_sharing import GPU_SHARING_ANNOTATION, GpuSharing, configured_gpu_sharing
from .inference_server import INFERENCE_SERVER_ANNOTATION, InferenceServer, configured_inference_server
from .naming import (
    get_edge_inference_deployment_name,
    get_edge_inference_model_name,
    get_edge_inference_service_name,
    is_edge_inference_deployment_name,
    is_edge_inference_service_name,
)

logger = logging.getLogger(__name__)

# The `app` label on inference pods, which inference Deployments and Services select on.
INFERENCE_SERVER_APP_LABEL = "inference-server"
DETECTOR_ID_ANNOTATION = "groundlight.dev/detector-id"
# Pod template annotation recording the checksum of the inference template a deployment's pods were rendered from.
POD_TEMPLATE_CHECKSUM_ANNOTATION = "groundlight.dev/pod-template-checksum"
# Pod template annotation recording the model version a deployment's pods were rolled out for.
MODEL_VERSION_ANNOTATION = "groundlight.dev/model-version"


def pod_template_checksum(inference_template: str) -> str:
    """Checksum of the Deployment pod template in `inference_template`, before per-detector substitution.

    It changes with every chart value rendered into the inference pods (such as `inferenceDeployment.workers` or
    `inferenceTag`), but not with the Deployment's replicas or the Service. Deployments record it, so changing how
    it is computed moves every detector on every device once.
    """
    deployment = next(doc for doc in yaml.safe_load_all(inference_template) if doc and doc["kind"] == "Deployment")
    canonical = json.dumps(deployment["spec"]["template"], sort_keys=True)
    return hashlib.sha256(canonical.encode()).hexdigest()[:16]


class InferenceDeploymentManager:
    def __init__(self) -> None:
        self._setup_kube_client()
        self._inference_deployment_template = self._load_inference_deployment_template()
        self._pod_template_checksum = pod_template_checksum(self._inference_deployment_template)

    def _set_runtime_annotations(self, ann: dict, detector_id: str, is_oodd: bool, model_version: int | None) -> None:
        """Populate standard runtime annotations for inference pods."""
        ann[DETECTOR_ID_ANNOTATION] = detector_id
        ann["groundlight.dev/model-name"] = get_edge_inference_model_name(detector_id, is_oodd)
        ann[MODEL_VERSION_ANNOTATION] = str(model_version)

    def _annotate_pod_template(self, doc: dict, detector_id: str, is_oodd: bool, model_version: int | None) -> None:
        """Ensure the Pod template has an annotations map and set runtime values on it."""
        tpl = doc.setdefault("spec", {}).setdefault("template", {})
        md = tpl.setdefault("metadata", {})
        ann = md.setdefault("annotations", {})
        self._set_runtime_annotations(ann, detector_id, is_oodd, model_version)

    def _setup_kube_client(self) -> None:
        """Sets up the kubernetes client in order to access resources in the cluster."""
        # Requires the application to be running inside kubernetes.
        config.load_incluster_config()

        # Kubernetes resources are split across various API groups based on their functionality.
        # The `AppsV1Api` client manages resources related to workloads, such as Deployments, StatefulSets, etc.
        # The `CoreV1Api` client, on the other hand, handles core cluster resources like Pods, Services, and Namespaces.
        # Using both clients in order to create the deployment and service for the inference containers.
        self._app_kube_client = kube_client.AppsV1Api()
        self._core_kube_client = kube_client.CoreV1Api()

        if not os.path.exists(KUBERNETES_NAMESPACE_PATH):
            raise FileNotFoundError(f"Could not find kubernetes namespace file at {KUBERNETES_NAMESPACE_PATH}.")
        with open(KUBERNETES_NAMESPACE_PATH, "r") as f:
            self._target_namespace = f.read().strip()
        logger.info(f"Using {self._target_namespace} namespace.")

    @property
    def namespace(self) -> str:
        """The namespace every inference resource is listed, created, and deleted in."""
        return self._target_namespace

    def _load_inference_deployment_template(self) -> str:
        """Loads the inference deployment template."""
        if os.path.exists(INFERENCE_DEPLOYMENT_TEMPLATE_PATH):
            with open(INFERENCE_DEPLOYMENT_TEMPLATE_PATH, "r") as f:
                return f.read()

        raise FileNotFoundError(
            f"Could not find k3s inference deployment template at {INFERENCE_DEPLOYMENT_TEMPLATE_PATH}"
        )

    def _create_from_kube_manifest(self, namespace: str, manifest: str) -> None:
        """
        Applies manifest to the kubernetes namespace. This is not blocking since the kubernetes API
        creates deployments and services asynchronously.
        """
        logger.debug(f"Applying kubernetes manifest to namespace `{namespace}`...")
        for document in yaml.safe_load_all(manifest):
            try:
                if document["kind"] == "Service":
                    self._core_kube_client.create_namespaced_service(namespace=namespace, body=document)
                elif document["kind"] == "Deployment":
                    self._app_kube_client.create_namespaced_deployment(namespace=namespace, body=document)
                else:
                    raise NotImplementedError(f"Unsupported kubernetes manifest kind: {document['kind']}")

            except kube_client.rest.ApiException as e:
                if e.status == 409:
                    logger.error(f"Failed to create a kubernetes service or deployment because it already exists: {e}")
                else:
                    raise e

    def _substitute_placeholders(self, service_name: str, deployment_name: str, model_name: str) -> str:
        inference_deployment = self._inference_deployment_template
        inference_deployment = inference_deployment.replace("placeholder-inference-service-name", service_name)
        inference_deployment = inference_deployment.replace("placeholder-inference-deployment-name", deployment_name)

        inference_deployment = inference_deployment.replace(
            "placeholder-inference-instance-name", f"instance-{model_name.replace('/', '-')}"
        )

        inference_deployment = inference_deployment.replace("placeholder-model-name", model_name)
        return inference_deployment.strip()

    def create_inference_deployment(self, detector_id: str, is_oodd: bool = False) -> None:
        """
        Creates an inference deployment (primary or OODD) for a given detector ID.

        This method substitutes placeholders in the inference deployment template
        with the provided detector ID, service name, and deployment name, and then
        applies the manifest to the Kubernetes namespace.

        Args:
            detector_id (str): The unique identifier for the detector for which
                               the inference deployment is to be created.
            is_oodd (bool): Whether to create an OODD inference deployment.
        """
        docs = self._render_inference_manifest(detector_id, is_oodd)
        self._create_from_kube_manifest(namespace=self._target_namespace, manifest=yaml.safe_dump_all(docs))

    def _render_inference_manifest(self, detector_id: str, is_oodd: bool) -> list[dict]:
        """Render a detector's inference Service and Deployment from the current template."""
        deployment_name = get_edge_inference_deployment_name(detector_id, is_oodd)
        service_name = get_edge_inference_service_name(detector_id, is_oodd)
        model_name = get_edge_inference_model_name(detector_id, is_oodd)
        inference_deployment = self._substitute_placeholders(
            service_name=service_name, deployment_name=deployment_name, model_name=model_name
        )

        model_version = get_current_model_version(MODEL_REPOSITORY_PATH, detector_id, is_oodd=is_oodd)
        docs = list(yaml.safe_load_all(inference_deployment))
        for doc in docs:
            if doc.get("kind") == "Deployment":
                self._annotate_pod_template(doc, detector_id, is_oodd, model_version)
                annotations = doc["spec"]["template"]["metadata"]["annotations"]
                annotations[POD_TEMPLATE_CHECKSUM_ANNOTATION] = self._pod_template_checksum
        return docs

    @staticmethod
    def deployment_inference_server(deployment: V1Deployment) -> InferenceServer:
        """The server a deployment's pods run. Pods from before the annotation existed run FastAPI."""
        annotations = deployment.spec.template.metadata.annotations or {}
        return InferenceServer(annotations.get(INFERENCE_SERVER_ANNOTATION, InferenceServer.FASTAPI.value))

    @staticmethod
    def deployment_gpu_sharing(deployment: V1Deployment) -> GpuSharing:
        """How a deployment's pods share the GPU. Pods from before the annotation existed don't use MPS."""
        annotations = deployment.spec.template.metadata.annotations or {}
        return GpuSharing(annotations.get(GPU_SHARING_ANNOTATION, GpuSharing.NONE.value))

    @staticmethod
    def deployment_gpu_placement(deployment: V1Deployment) -> GpuPlacement:
        """How a deployment's pods choose their GPUs. Pods from before the annotation existed don't use the ledger."""
        annotations = deployment.spec.template.metadata.annotations or {}
        return GpuPlacement(annotations.get(GPU_PLACEMENT_ANNOTATION, GpuPlacement.NONE.value))

    @staticmethod
    def deployment_pod_template_checksum(deployment: V1Deployment) -> str | None:
        """The checksum of the inference template a deployment's pods were rendered from, if recorded."""
        annotations = deployment.spec.template.metadata.annotations or {}
        return annotations.get(POD_TEMPLATE_CHECKSUM_ANNOTATION)

    def pod_template_is_outdated(self, deployment: V1Deployment) -> bool:
        """True if a deployment's pods were rendered from a different inference template than the current one,
        or run a different inference server, GPU sharing or GPU placement than configured.

        Deployments that predate the checksum annotation count as outdated.
        """
        return (
            self.deployment_pod_template_checksum(deployment) != self._pod_template_checksum
            or self.deployment_inference_server(deployment) != configured_inference_server()
            or self.deployment_gpu_sharing(deployment) != configured_gpu_sharing()
            or self.deployment_gpu_placement(deployment) != configured_gpu_placement()
        )

    @staticmethod
    def deployment_model_version(deployment: V1Deployment) -> str | None:
        """The model version a deployment's pods were rolled out for, if recorded."""
        annotations = deployment.spec.template.metadata.annotations or {}
        return annotations.get(MODEL_VERSION_ANNOTATION)

    def model_version_is_behind(self, deployment: V1Deployment, detector_id: str, is_oodd: bool = False) -> bool:
        """True if a deployment was rolled out for a different model version than the current one on disk.

        A version saved without a rollout, such as a primary version committed before its OODD save failed, is
        caught here on the next cycle. Deployments without the annotation don't count as behind.
        """
        recorded = self.deployment_model_version(deployment)
        if recorded is None:
            return False
        return recorded != str(get_current_model_version(MODEL_REPOSITORY_PATH, detector_id, is_oodd=is_oodd))

    def rerender_inference_deployment(self, detector_id: str, is_oodd: bool = False) -> None:
        """Replace a deployment's pod template with one rendered from the current template.

        Model rollouts only patch an existing deployment, so its pods keep the pod template they were
        created with, including settings such as the inference server, GPU sharing and model instance
        count. Replacing the whole pod template moves them to the current template without leaving the old
        settings' probes, ports, env, or volumes behind, and the rolling update starts the new pod before it
        stops the old one.
        """
        deployment_name = get_edge_inference_deployment_name(detector_id, is_oodd)
        deployment = next(
            doc for doc in self._render_inference_manifest(detector_id, is_oodd) if doc.get("kind") == "Deployment"
        )
        template = deployment["spec"]["template"]
        # A deployment already on the configured settings can render to the template it already has, and a
        # no-op patch would not roll it. Stamping a restart guarantees a rollout the caller can wait on.
        template["metadata"]["annotations"]["kubectl.kubernetes.io/restartedAt"] = datetime.now().isoformat()
        logger.info(f"Moving inference deployment {deployment_name} to the configured pod template")
        self._app_kube_client.patch_namespaced_deployment(
            name=deployment_name,
            namespace=self._target_namespace,
            # A list body is sent as a JSON patch, which replaces the pod template instead of merging into it.
            body=[{"op": "replace", "path": "/spec/template", "value": template}],
        )

    def get_inference_deployment(self, deployment_name: str) -> V1Deployment | None:
        """
        Retrieves the inference deployment for a given deployment name.

        Args:
            deployment_name (str): The unique identifier for the deployment to be retrieved.

        Returns:
            Optional[V1Deployment]: The deployment object if it exists, otherwise None.
        """
        try:
            deployment = self._app_kube_client.read_namespaced_deployment(
                name=deployment_name, namespace=self._target_namespace
            )
            return deployment
        except kube_client.rest.ApiException as e:
            if e.status == status.HTTP_404_NOT_FOUND:
                logger.debug(
                    f"Deployment {deployment_name} does not currently exist in namespace {self._target_namespace}."
                )
                return None
            raise e

    def get_or_create_inference_deployment(self, detector_id: str, is_oodd: bool = False) -> V1Deployment | None:
        """
        Retrieves an existing inference deployment for the specified detector ID, or creates a new
        one if it does not exist.

        Args:
            detector_id (str): The unique identifier for the detector whose inference deployment
                               is to be retrieved or created.
            is_oodd (bool): Whether the inference deployment is for an OODD model.

        Returns:
            Optional[V1Deployment]: The existing deployment if found, otherwise None if a new
                                    deployment is created.
        """
        deployment_name = get_edge_inference_deployment_name(detector_id, is_oodd)
        deployment = self.get_inference_deployment(deployment_name)
        if deployment is not None:
            return deployment

        logger.debug(
            f"Deployment for {detector_id} with deployment name {deployment_name} does not currently exist in namespace {self._target_namespace}."
        )
        self.create_inference_deployment(detector_id=detector_id, is_oodd=is_oodd)
        return None

    def update_inference_deployment(self, detector_id: str, is_oodd: bool = False) -> bool:
        """
        Updates the inference deployment for a given detector ID.

        This method checks if an inference deployment already exists for the specified detector ID.
        If it does not exist, it creates a new deployment. If it exists, it updates the deployment
        by setting the appropriate environment variables and annotations to ensure the correct model
        is loaded and the deployment is restarted.

        Args:
            detector_id (str): The unique identifier for the detector whose inference deployment
                               needs to be updated.
            is_oodd (bool): Whether the inference deployment is for an OODD model.

        Returns:
            bool: True if the deployment was updated, False if a new deployment was created.
        """
        deployment_name = get_edge_inference_deployment_name(detector_id, is_oodd)
        deployment = self.get_or_create_inference_deployment(detector_id, is_oodd)
        if deployment is None:
            logger.info(f"Creating a new inference deployment: {deployment_name}")
            return False

        if deployment.spec.template.metadata.annotations is None:
            deployment.spec.template.metadata.annotations = {}
        now_iso = datetime.now().isoformat()
        deployment.spec.template.metadata.annotations["kubectl.kubernetes.io/restartedAt"] = now_iso

        # Set annotations with intended runtime details
        model_version = get_current_model_version(MODEL_REPOSITORY_PATH, detector_id, is_oodd=is_oodd)
        ann = deployment.spec.template.metadata.annotations
        self._set_runtime_annotations(ann, detector_id, is_oodd, model_version)

        # Set the correct model name for this inference deployment
        for env_var in deployment.spec.template.spec.containers[0].env:
            if env_var.name == "MODEL_NAME":
                model_name = get_edge_inference_model_name(detector_id, is_oodd)
                env_var.value = model_name
                break

        logger.info(f"Patching an existing inference deployment: {deployment_name}")
        self._app_kube_client.patch_namespaced_deployment(
            name=deployment_name, namespace=self._target_namespace, body=deployment
        )
        return True

    def list_inference_deployments(self) -> list[V1Deployment]:
        """Return the inference Deployments in this manager's namespace.

        A Deployment counts only if it has an inference deployment name and selects inference-server pods.
        """
        deployments = self._app_kube_client.list_namespaced_deployment(namespace=self._target_namespace).items
        return [
            d
            for d in deployments
            if is_edge_inference_deployment_name(d.metadata.name)
            and (d.spec.selector.match_labels or {}).get("app") == INFERENCE_SERVER_APP_LABEL
        ]

    def list_inference_services(self) -> list[V1Service]:
        """Return the inference Services in this manager's namespace.

        A Service counts only if it has an inference service name and selects inference-server pods.
        """
        services = self._core_kube_client.list_namespaced_service(namespace=self._target_namespace).items
        return [
            s
            for s in services
            if is_edge_inference_service_name(s.metadata.name)
            and (s.spec.selector or {}).get("app") == INFERENCE_SERVER_APP_LABEL
        ]

    def delete_inference_resources(self, deployment_name: str | None = None, service_name: str | None = None) -> None:
        """Delete an inference Deployment and/or Service by name. 404s are ignored."""
        deletions = []
        if deployment_name is not None:
            deletions.append((deployment_name, self._app_kube_client.delete_namespaced_deployment))
        if service_name is not None:
            deletions.append((service_name, self._core_kube_client.delete_namespaced_service))

        for name, delete_fn in deletions:
            try:
                delete_fn(name=name, namespace=self._target_namespace)
                logger.info(f"Deleted {name} in namespace {self._target_namespace}")
            except kube_client.rest.ApiException as e:
                if e.status == status.HTTP_404_NOT_FOUND:
                    logger.debug(f"{name} not found in namespace {self._target_namespace}, skipping deletion")
                else:
                    raise

    def delete_inference_deployment(self, detector_id: str, is_oodd: bool = False) -> None:
        """Delete the K8s Deployment and Service for a detector. 404s are ignored."""
        self.delete_inference_resources(
            deployment_name=get_edge_inference_deployment_name(detector_id, is_oodd),
            service_name=get_edge_inference_service_name(detector_id, is_oodd),
        )

    def inference_pods_gone(self, instance_label: str) -> bool:
        """Return True when no inference-server pods with this `instance` label remain in the namespace."""
        pod_list = self._core_kube_client.list_namespaced_pod(
            namespace=self._target_namespace,
            label_selector=f"app={INFERENCE_SERVER_APP_LABEL},instance={instance_label}",
        )
        if pod_list.items:
            logger.debug(f"{len(pod_list.items)} pod(s) with instance={instance_label} still running")
            return False
        return True

    def is_inference_deployment_fully_deleted(self, detector_id: str, is_oodd: bool = False) -> bool:
        """Return True only when the Deployment is gone AND zero pods remain (RAM/VRAM freed)."""
        deployment_name = get_edge_inference_deployment_name(detector_id, is_oodd)
        if self.get_inference_deployment(deployment_name) is not None:
            return False

        instance_label = f"instance-{get_edge_inference_model_name(detector_id, is_oodd).replace('/', '-')}"
        return self.inference_pods_gone(instance_label)

    def is_inference_deployment_rollout_complete(self, deployment_name: str) -> bool:
        """
        Checks if the rollout of the inference deployment for a given deployment name is complete.

        This method retrieves the deployment associated with the specified detector ID and compares
        the desired number of replicas with the updated and available replicas. If all these values
        match, AND there are no leftover terminating pods, the rollout is considered complete.

        Args:
            deployment_name (str): The name of the deployment whose rollout status needs to be
                checked.

        Returns:
            bool: True if the deployment rollout is complete, False otherwise.
        """

        # Fetch the Deployment object
        deployment = self.get_inference_deployment(deployment_name)
        if deployment is None:
            return False

        # Check replica counts
        desired = deployment.spec.replicas or 0
        updated = deployment.status.updated_replicas or 0
        available = deployment.status.available_replicas or 0
        total = deployment.status.replicas or 0

        replica_str = f"(replicas: total={total}, desired={desired}, updated={updated}, available={available})"

        if desired != updated or desired != available or desired != total:
            logger.debug(f"Inference deployment rollout for {deployment_name} is not yet complete. {replica_str}")
            return False

        # deployment.status.replicas excludes terminating pods, but they still
        # hold GPU memory until their process fully exits. List actual pods to
        # ensure none are lingering.
        selector = deployment.spec.selector.match_labels or {}
        label_str = ",".join(f"{k}={v}" for k, v in selector.items())
        pod_list = self._core_kube_client.list_namespaced_pod(
            namespace=self._target_namespace, label_selector=label_str
        )
        if len(pod_list.items) > desired:
            logger.debug(
                f"Rollout for {deployment_name} has correct replica counts {replica_str} "
                f"but {len(pod_list.items)} pod(s) still exist (expected {desired})"
            )
            return False

        return True
