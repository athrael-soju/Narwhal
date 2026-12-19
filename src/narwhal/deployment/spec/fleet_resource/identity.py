"""Names, annotations, environment variables and limits of the NarwhalFleet resource."""

from __future__ import annotations

from ....contracts import API_GROUP as GROUP
from ... import model_fetch
from ...kubernetes.graph import KUBERNETES_GRAPH
from ...pipeline.commands import STAGE_LIMITS
from ...pipeline.deploy_graph import DEPLOY_GRAPH
from .. import topology

STATE_CLAIM_ENV = "NARWHAL_KUBERNETES_STATE_CLAIM"

VERSION = "v1alpha1"
API_VERSION = f"{GROUP}/{VERSION}"
KIND = "NarwhalFleet"
LIST_KIND = f"{KIND}List"
PLURAL = "narwhalfleets"
SINGULAR = "narwhalfleet"
CRD_NAME = f"{PLURAL}.{GROUP}"
NAME = "fleet"


def qualified(name: str) -> str:
    """Name qualified by the Narwhal API group."""
    return f"{GROUP}/{name}"


PLACEMENT_GATE = qualified("placement")
ATTESTATION_PORT = qualified("attestation-port")
GATE_LABEL = qualified("gate")
CONFIG_SHA256 = qualified("config-sha256")
SCHEMA_SHA256 = qualified("schema-sha256")
REQUESTED_AT = qualified("requested-at")
EXPORT_REQUEST = qualified("export-request")
FLEET_REQUEST = qualified("fleet-request")
CONTROLLER_LEASE = f"controller.{GROUP}"
CLI_MANAGER = "narwhal-cli"
CRD_LABELS = {"app.kubernetes.io/name": "narwhal", "app.kubernetes.io/part-of": "narwhal"}

READY = "Ready"
RECONCILING = "Reconciling"
STALLED = "Stalled"
STOPPED = "Stopped"
ENGINE_NODES_READY = "EngineNodesReady"
CONDITIONS = (READY, RECONCILING, STALLED, STOPPED, ENGINE_NODES_READY)
STAGE_CONDITION = f"stage.{GROUP}/"
STAGES = KUBERNETES_GRAPH.order()
TIMEOUT_STAGES = (
    *STAGES,
    *sorted((set(DEPLOY_GRAPH.order()) | set(STAGE_LIMITS)) - set(STAGES)),
)


def stage_condition(stage: str) -> str:
    """Condition type that reports a stage of the Kubernetes graph."""
    if stage not in STAGES:
        raise ValueError(f"{stage} is not a stage of the Kubernetes graph")
    return STAGE_CONDITION + stage


ENGINE_SERVICE = "engines"
ATTESTATION_PATH = "/v1/attestation"
MODEL_MOUNT = "/model"
NAMESPACE_ENV = "NARWHAL_KUBERNETES_NAMESPACE"
FLEET_UID_ENV = "NARWHAL_KUBERNETES_FLEET_UID"
HAPROXY_IMAGE_ENV = "NARWHAL_KUBERNETES_HAPROXY_IMAGE"
FABRIC_IMAGE_ENV = "NARWHAL_KUBERNETES_FABRIC_IMAGE"
ROUTERS_ENV = "NARWHAL_KUBERNETES_ROUTERS"
CONTROL_TOKEN_SECRET_ENV = "NARWHAL_KUBERNETES_CONTROL_TOKEN_SECRET"
ROUTER_TOKEN_SECRET = {"name": "narwhal-router-token", "key": "token"}
ENGINE_KEY_SECRET = {"name": "narwhal-engine-key", "key": "key"}
ATTESTATION_KEY_SECRET = {"name": "narwhal-attestation-key", "key": "key"}
ATTESTATION_KEY_MOUNT = "/narwhal-attestation"
GENERATED_SECRETS = (ROUTER_TOKEN_SECRET, ENGINE_KEY_SECRET, ATTESTATION_KEY_SECRET)
NODE_COUNT_ENV = "NARWHAL_KUBERNETES_NODE_COUNT"
NODE_SELECTOR_ENV = "NARWHAL_KUBERNETES_NODE_SELECTOR"
MAX_NODE_LABELS = 16
TOLERATIONS_ENV = "NARWHAL_KUBERNETES_TOLERATIONS"
MAX_TOLERATIONS = 16
GPUS_PER_ENGINE_ENV = topology.GPUS_PER_ENGINE
MAX_GPUS_PER_ENGINE = 64
GPU_IDS_ENTRY = r"NARWHAL_(NODE_[0-9]+_)?GPU_IDS"
MODEL_TOKEN_SECRET_ENV = "NARWHAL_KUBERNETES_MODEL_TOKEN_SECRET"
FETCH_FIELDS = {
    model_fetch.SOURCE_ENV: "source",
    model_fetch.REVISION_ENV: "revision",
    model_fetch.ENDPOINT_ENV: "endpoint",
    model_fetch.REGION_ENV: "region",
}
FETCH_VARIABLES = tuple(FETCH_FIELDS)
SHARED_SECRET = (
    "controlTokenSecret must not name the Secret and key of engines.apiKeySecret; keep the "
    "control token in its own Secret"
)
HAPROXY_ENV = "NARWHAL_KUBERNETES_HAPROXY"
ROUTER_VOLUME_LIMIT = "1Gi"
ROUTER_REQUESTS = {"cpu": "500m", "memory": "512Mi"}
HAPROXY_REQUESTS = {"cpu": "100m", "memory": "256Mi"}
ROUTER_CLAIM_SIZE = "spec.routers.size is required with spec.routers.storageClassName"
HAPROXY_REPLICAS = 2
TIMEOUT_ENV = "NARWHAL_STAGE_TIMEOUT_SECONDS"

LAUNCH_REFUSED = (
    r"^NARWHAL_(NODE_[0-9]+_)?("
    r"KUBERNETES_.*|KUBECTL|HELM|ENGINE_(IMAGE|MODEL_NAME|PORT|LAUNCH_CONFIG)|ATTEST_PORT"
    r"|KV_SIDE_CHANNEL_PORT|NCCL_PORT|UCX_TCP_PORT_RANGE"
    r"|MODEL_(TREE_SHA256|PATH|SHA256|DIR|SOURCE(_.*)?)|URL|ATTESTATION_URL|IP|FABRIC_.*|RDMA_.*"
    r"|RUN_DIR|ROUTER_.*|TTFT_S|TPOT_S|FIRST_TOKEN_MARGIN_S|PROFILE_.*|CALIBRATION_.*"
    r"|STAGE_.*|TRIAL_.*|SSH.*|HOSTS|FLEET(_.*)?|LAUNCH_CONFIG|WHEEL.*|REQUIREMENTS.*|TOOLS_COMMIT"
    r"|DEPLOYMENT_.*|ROLE|POD_.*|NODE_NAME|GPUS_PER_ENGINE|MEDIA_DOMAINS"
    r"|.*(SECRET|PASSWORD|PASSWD|CREDENTIAL|APIKEY).*|(.*_)?(TOKENS?|KEYS?|CREDS)(_.*)?"
    r")$"
)

MAX_ENGINES = 64
MAX_LAUNCH = 64
MAX_ROUTER_ARGS = 32
MAX_RETAINED_RUNS = 16
MAX_ATTRIBUTES = 32
WEEK_SECONDS = 7 * 24 * 3600
