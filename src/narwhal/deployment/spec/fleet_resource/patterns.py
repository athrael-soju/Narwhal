"""The regular expressions and lengths the schema's fields share."""

from __future__ import annotations

CONTROL = r"[\x00-\x1f\x7f-\x9f]"


PRINTABLE = r"^[^\x00-\x1f\x7f-\x9f]*$"


NORMALISED = r"^(/[^/\x00-\x1f\x7f-\x9f]+)+$"


HOST_PATH_REFUSED = (
    r"^/(proc|sys|dev|run|var/run|etc|boot|root|home|host|var/log|var/snap|opt/cni"
    r"|var/lib/(kubelet|etcd|containerd|docker|containers|cri-o|crio|rancher|k0s|cni))(/|$)"
    r"|^/(var|var/lib|opt)$"
)


DIGEST = r"^[^\s@\x00-\x1f\x7f-\x9f]+@sha256:[0-9a-f]{64}$"


DNS_LABEL = r"[a-z0-9]([-a-z0-9]*[a-z0-9])?"


DNS_SUBDOMAIN = rf"^{DNS_LABEL}(\.{DNS_LABEL})*$"


RESOURCE = r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?/[A-Za-z0-9]([-A-Za-z0-9_.]*[A-Za-z0-9])?$"


# A decimal number as a string: the Kubernetes API conventions keep floating point out of a spec.
DECIMAL = r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,6})?$"


QUANTITY = r"^[0-9]+(\.[0-9]+)?([KMGTPE]i?)?$"


SHA256 = r"^[0-9a-f]{64}$"


UID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"


TIME = 64


DOT_SEGMENT = r"(^|/)\.\.?(/|$)"


# A Linux interface name: at most 15 characters, none of them '/', whitespace or a character a
# shell reads, as the host probes quote it anyway.
FABRIC_INTERFACE = r"^[A-Za-z0-9_.@-]{1,15}$"


# A cluster pulls the image, so it needs a registry digest.
ENGINE_IMAGE = r"^(sha256:[0-9a-f]{64}|[^\s@\x00-\x1f\x7f-\x9f]+@sha256:[0-9a-f]{64})$"


DESTINATION = r"^[^-\s\x00-\x1f\x7f-\x9f][^\s\x00-\x1f\x7f-\x9f]*$"


HOST_NAME = rf"^{DNS_LABEL}$"


ORIGIN = r"^http://[^\s/\x00-\x1f\x7f-\x9f]+/?$"


PATH = r"^[^\x00-\x1f\x7f-\x9f]+$"
