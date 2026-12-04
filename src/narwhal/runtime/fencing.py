"""The router's lease epoch at the engine sidecars: the fence it raises and the writes it signs."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

import httpx

from ..engines.fence import FencedWrites, StaleLeaseEpoch, announce, sidecar_base

if TYPE_CHECKING:
    from ..serving.router.routing import NarwhalRouter

log = logging.getLogger("narwhal.app")


def fences(router: NarwhalRouter) -> bool:
    """Whether the router sends its engine role writes through the sidecars with its epoch."""
    return (
        router.lease is not None
        and router.engine_key is not None
        and bool(router.role_switch.write_paths)
    )


def _unfenced(router: NarwhalRouter, sidecar: str) -> None:
    if sidecar not in router.unfenced:
        router.unfenced.add(sidecar)
        log.warning(
            "the sidecar %s has no lease fence; the router sends its role writes to the engine "
            "directly, and the sidecar cannot refuse them for a stale lease epoch",
            sidecar,
        )


def write_transport(
    router: NarwhalRouter, url: str, attestation_url: str | None
) -> httpx.AsyncBaseTransport | None:
    """Transport that signs an engine's role writes with the lease epoch, or None unfenced."""
    if not fences(router) or not attestation_url or router.engine_key is None:
        return None
    return FencedWrites(
        router.lifecycle_transport or httpx.AsyncHTTPTransport(),
        engine=url,
        sidecar=sidecar_base(attestation_url),
        key=router.engine_key,
        epoch=router.lease_epoch,
        paths=router.role_switch.write_paths,
        on_unfenced=lambda sidecar: _unfenced(router, sidecar),
    )


async def announce_epoch(router: NarwhalRouter) -> str:
    """Raise every sidecar's fence to the router's lease epoch, and return why one refused it."""
    specs = [spec for spec in router.membership if spec.attestation_url]
    if not fences(router) or router.engine_key is None or not specs:
        return ""
    key, epoch = router.engine_key, router.lease_epoch
    async with httpx.AsyncClient(
        timeout=router.cfg.health_timeout_s, transport=router.lifecycle_transport
    ) as client:
        results = await asyncio.gather(
            *(
                announce(client, sidecar_base(str(spec.attestation_url)), key, epoch)
                for spec in specs
            ),
            return_exceptions=True,
        )
    raised = []
    for spec, result in zip(specs, results, strict=True):
        if isinstance(result, StaleLeaseEpoch):
            return (
                f"the sidecar of {spec.iid} refused lease epoch {epoch}: it has seen epoch "
                f"{result.fence}"
            )
        if isinstance(result, (httpx.HTTPError, ValueError, KeyError, TypeError)):
            log.warning(
                "could not raise the lease fence of %s to epoch %d: %s: %s",
                spec.iid,
                epoch,
                type(result).__name__,
                result,
            )
        elif isinstance(result, BaseException):
            raise result
        elif result is None:
            _unfenced(router, sidecar_base(str(spec.attestation_url)))
        else:
            raised.append(spec.iid)
    if raised:
        log.info("raised the lease fence of %s to epoch %d", ", ".join(raised), epoch)
    return ""
