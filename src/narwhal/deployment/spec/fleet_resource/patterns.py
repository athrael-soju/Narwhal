"""Regular expressions shared by the NarwhalFleet schema and its checks."""

from __future__ import annotations

CONTROL = r"[\x00-\x1f\x7f-\x9f]"


PRINTABLE = r"^[^\x00-\x1f\x7f-\x9f]*$"


NORMALIZED = r"^(/[^/\x00-\x1f\x7f-\x9f]+)+$"


HOST_PATH_REFUSED = (
    r"^/(proc|sys|dev|run|var/run|etc|boot|root|home|host|var/log|var/snap|opt/cni"
    r"|var/lib/(kubelet|etcd|containerd|docker|containers|cri-o|crio|rancher|k0s|cni))(/|$)"
    r"|^/(var|var/lib|opt)$"
)


DIGEST = r"^[^\s@\x00-\x1f\x7f-\x9f]+@sha256:[0-9a-f]{64}$"


DNS_LABEL = r"[a-z0-9]([-a-z0-9]*[a-z0-9])?"


DNS_SUBDOMAIN = rf"^{DNS_LABEL}(\.{DNS_LABEL})*$"


RESOURCE = r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?/[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?$"


DECIMAL = r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,6})?$"


QUANTITY = r"^[0-9]+(\.[0-9]+)?(k|[MGTPE]|[KMGTPE]i)?$"


CPU_QUANTITY = r"^([0-9]+m|[0-9]+(\.[0-9]{1,3})?)$"


SHA256 = r"^[0-9a-f]{64}$"


UID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


TIME = 64


DOT_SEGMENT = r"(^|/)\.\.?(/|$)"


FABRIC_INTERFACE = r"^[A-Za-z0-9_.@-]{1,15}$"


ENGINE_IMAGE = r"^(sha256:[0-9a-f]{64}|[^\s@\x00-\x1f\x7f-\x9f]+@sha256:[0-9a-f]{64})$"


DESTINATION = r"^[^-\s\x00-\x1f\x7f-\x9f][^\s\x00-\x1f\x7f-\x9f]*$"


HOST_NAME = rf"^{DNS_LABEL}$"


ORIGIN = r"^http://[^\s/\x00-\x1f\x7f-\x9f]+/?$"


TLS_ORIGIN = r"^https://[^\s/\x00-\x1f\x7f-\x9f]+/?$"


BIND_ADDRESS = r"^(\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+):[0-9]{1,5}$"


PATH = r"^[^\x00-\x1f\x7f-\x9f]+$"
