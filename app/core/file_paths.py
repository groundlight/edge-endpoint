ACTIVE_EDGE_CONFIG_PATH = "/opt/groundlight/edge/config/active-edge-config.yaml"
# One file per detector, on the hostPath mounted into every edge-endpoint worker.
# The PVC root is also the inference model repository, so this clock does not live there.
ESCALATION_COOLDOWN_DIR = "/opt/groundlight/device/escalation-cooldowns"
HELM_CONFIGMAP_PATH = "/etc/groundlight/edge-config/edge-config.yaml"
INFERENCE_DEPLOYMENT_TEMPLATE_PATH = "/etc/groundlight/inference-deployment/inference_deployment_template.yaml"

# A file with the namespace to be operating within
# TODO: this should just be an environment variable
KUBERNETES_NAMESPACE_PATH = "/etc/groundlight/kubernetes-namespace/namespace"

# Path to the database file.
# This must also match the path used in the PersistentVolumeClaim definition for the database.
DATABASE_FILEPATH = "/opt/groundlight/edge/sqlite/sqlite.db"

# Path to the model repository.
MODEL_REPOSITORY_PATH = "/opt/groundlight/edge/serving/model-repo"

# The device's GPUs and the Triton image's TensorRT version, written by the chart's runtime probe (tensorrt mode only).
# It's on the PVC because the probe runs in its own pod and the PVC is the volume every setup shares with it.
TRT_RUNTIME_PATH = f"{MODEL_REPOSITORY_PATH}/.trt-runtime.json"

# Path to the database log file. This will contain all SQL queries executed by the ORM.
DATABASE_ORM_LOG_FILE = "sqlalchemy.log"
DATABASE_ORM_LOG_FILE_SIZE = 10_000_000  # 10 MB
