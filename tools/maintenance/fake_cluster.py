"""The fake cluster names and images that the tests and the chart end-to-end run share."""

NAMESPACE = "fleet"
NODES = {"engine-1": "gpu-a", "engine-2": "gpu-b"}
IMAGE = "registry.example/engine@sha256:" + "e" * 64
FABRIC_IMAGE = "registry.example/fabric@sha256:" + "b" * 64
TREE = "f" * 64
CONTROL_SECRET_NAME = "router-token-v1"
CONTROL_SECRET_KEY = "token"
RDMA = "rdma.example.com/hca"
