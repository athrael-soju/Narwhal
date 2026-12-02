"""A measured profile store for the profiling tests."""

import json
from dataclasses import asdict

from narwhal.profiling.store import ProfileStore


def measured_store(path, rows):
    store = ProfileStore(path, load=False)
    for row in rows:
        store.put(row)
    path.with_suffix(".samples.json").write_text(
        json.dumps({"engines": {row.iid: {"profile": asdict(row)} for row in rows}})
    )
    return path
