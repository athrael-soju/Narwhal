"""Router engine contract derived from the attestation sidecars of a fleet."""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from typing import Any

import httpx

from ...backends import load as load_backend
from ...config import EngineContract, FleetConfig
from ...engines.attestation import (
    attested_launch,
    fetch_spec_identity,
    model_disagreement,
    model_identity,
    verify_attestation,
)
from .evidence import read_json, write_private_json


def finalize_fleet(path: Path) -> EngineContract:
    """Verify the sidecar attestation of every engine and write the contract to the fleet file."""
    if path.is_symlink():
        raise ValueError("Fleet configuration must be a regular private file")
    fleet = FleetConfig.load(path)
    contracts = []
    models: dict[str, dict[str, Any]] = {}
    headers = fleet.engine_headers()
    reader = load_backend(fleet.backend).identity
    with httpx.Client(timeout=fleet.health_timeout_s) as client:
        for engine in fleet.engines:
            identity = asyncio.run(fetch_spec_identity(fleet, engine, headers=headers))
            response = client.get(engine.attestation_url)
            response.raise_for_status()
            payload = response.json()
            raw = payload.get("contract")
            if not isinstance(raw, dict):
                raise ValueError(f"{engine.iid}: sidecar returned no contract")
            contract = EngineContract(**raw)
            failures = verify_attestation(payload, contract, identity)
            if failures:
                raise ValueError(f"{engine.iid}: " + "; ".join(failures))
            if missing := contract.missing(reader.contract_fields):
                raise ValueError(f"{engine.iid}: incomplete contract: " + ", ".join(missing))
            contracts.append(contract)
            models[engine.iid] = model_identity(attested_launch(payload))
    if not contracts or any(
        contract.fields() != contracts[0].fields() for contract in contracts[1:]
    ):
        raise ValueError("Engine sidecars report different contracts")
    if disagreement := model_disagreement(models):
        raise ValueError(f"Engine sidecars attest different model files: {disagreement}")
    raw_fleet = read_json(path)
    if "engine_contract" in raw_fleet:
        if raw_fleet["engine_contract"] != contracts[0].fields():
            raise ValueError("Existing router contract differs from the live sidecars")
        return contracts[0]
    raw_fleet["engine_contract"] = contracts[0].fields()
    backup = path.with_name(f"{path.stem}.before-attestation-{uuid.uuid4().hex}.json")
    write_private_json(backup, read_json(path))
    temporary = path.with_name(path.name + f".tmp-{uuid.uuid4().hex}")
    try:
        write_private_json(temporary, raw_fleet)
        parsed = FleetConfig.load(temporary)
        if parsed.engine_contract != contracts[0]:
            raise ValueError("Generated router contract failed fleet validation")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return contracts[0]
