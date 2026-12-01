from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from ..backends import load as load_backend
from ..engines.attestation import ENGINE_METRICS_PATH

if TYPE_CHECKING:
    from ..config import EngineSpec, FleetConfig


def scrape_targets(cfg: FleetConfig, engines: Iterable[EngineSpec]) -> list[dict[str, Any]]:
    """Return the Prometheus HTTP discovery groups of `engines`, one for each.

    An engine that guards its routes with the fleet's engine key is scraped through its
    attestation sidecar, which reads its metrics with the key. Prometheus holds no key.
    """
    backend = load_backend(cfg.backend)
    through_sidecar = bool(cfg.engine_api_key_env) and backend.identity.identity_needs_key
    groups = []
    for spec in engines:
        url = urlsplit(spec.url)
        path = url.path.rstrip("/") + backend.metrics.path
        if through_sidecar and spec.attestation_url:
            url, path = urlsplit(spec.attestation_url), ENGINE_METRICS_PATH
        groups.append(
            {
                "targets": [url.netloc.rpartition("@")[2]],
                "labels": {
                    "iid": spec.iid,
                    "backend": cfg.backend,
                    "__scheme__": url.scheme,
                    "__metrics_path__": path,
                },
            }
        )
    return groups
