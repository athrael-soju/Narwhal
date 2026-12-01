---
description: Restart Narwhal engines one at a time or in waves and detect process replacement.
---

# Engine restart and process replacement

The steps below are for engines that you start and stop by hand. [On a fleet that `narwhal deploy` runs](#on-a-fleet-that-narwhal-deploy-runs) gives the SSH hosts steps. On either target, `narwhal fleet drain` and `narwhal fleet readmit` drain and readmit an engine at the lease holder, as [`narwhal fleet`](../cli/Fleet.md) describes.

Prerequisites:

- a management host with `curl`, Python 3, and access to the router's private control endpoints
- the router's [control token](../HTTP-API.md#control-token) in `NARWHAL_ROUTER_TOKEN`, which every drain and readmission below sends. The router's [role shell](../deploy/02-Install.md#opening-a-role-shell) exports it
- a complete [`engine_contract`](../configuration/01-Fleet-Schema.md#engine-shape-and-compatibility-contract) in the fleet configuration
- external admission closed during replacement and profile activation

Before draining, record:

- the stop and start commands for the engine and its attestation sidecar
- their process or container identities
- the immutable build

Set `ROUTER_URL` to the router that holds the lease, at its own address and not the load balancer's. The load balancer answers the lifecycle and state routes with HTTP 404. The standby answers them with HTTP 503. The the loop below keeps the router whose `GET /narwhal/lifecycle` succeeds. On a `narwhal deploy` fleet the routers are at `spec.ssh.router.url` and `spec.ssh.standby.url`. A fleet with one router has only the first. After a takeover, set it again. Replace `e0` with the engine ID. Create a private run directory:

```bash
for url in http://router-a:8000 http://router-b:8000; do
  curl -fsS -o /dev/null "$url/narwhal/lifecycle" && ROUTER_URL=$url
done
echo "lease holder: ${ROUTER_URL:?no router holds the lease}"
RUN_DIR="runs/restart-$(date -u +%Y%m%dT%H%M%SZ)"
umask 077
mkdir -p "$RUN_DIR"
```

## On a fleet that `narwhal deploy` runs

No process manager restarts an engine that `narwhal deploy` started. Its container has no restart policy, and its launch directory starts one recorded engine. If you start an engine container again by hand, it has a new start time. Its sidecar then answers HTTP 503 `engine process changed`, `narwhal deploy status` reports `engine-start` as not holding, and the next run replaces the engine again. Restart the engine through `narwhal deploy run` instead. The engine IDs are `n1`, `n2` and so on, for the roles `engine-1`, `engine-2`.

1. Drain the engine as in [Drain the engine](#drain-the-engine), and wait for `ready to stop`.
2. On the engine's host, in the deployment directory, stop its container. The container ID is in `container.id` in the engine's newest launch directory, `runs/deploy/<run-id>/stages/engine-prepare/engine-<n>/attempt-<k>/launch/`:

    ```bash
    docker stop "$(cat runs/deploy/<run-id>/stages/engine-prepare/engine-<n>/attempt-<k>/launch/container.id)"
    ```

3. On the workstation, run `narwhal deploy run --run <run>`. It prepares a fresh launch directory, starts and attests the engine, restarts its sidecar and runs preflight. `router-start` readmits the engine to the router that controls the fleet. The rows for a stopped engine and a restarted engine process in [Rerunning after a change](../Deploy.md#rerunning-after-a-change) list this. The run profiles and calibrates again only when the engine's attested binding digest changed.
4. Check that `narwhal deploy status --run <run>` reports every stage as holding, and that `GET $ROUTER_URL/narwhal/lifecycle` reports the engine's `state` as `active`.

On vLLM, a stopped engine's GPU memory stays allocated while another engine on its host maps it for KV over CUDA IPC. This does not happen when every such engine [releases peer memory](../concepts/03-Failure-and-State.md#peer-memory-release). Their attestations report it in `launch.peer_release`. When one of them reports `false`, as with the default `UCX_CUDA_IPC_CACHE`, the restarted engine waits 180 seconds for the memory. It then fails `engine-start` with free GPU memory below its budget. In that case, stop every engine on that host. Drain the one engine, stop its container and then the containers of the host's other engines, and run `narwhal deploy run --run <run>`. It starts them all and readmits them.

Under `recovery.engine_restart_policy: whole_wave`, restart the engines as one wave. [Drain the wave](#drain-the-wave), wait for `wave.ready_to_stop`, stop every engine container as in step 2, and run `narwhal deploy run --run <run>`. The fleet serves nothing from the drain until `router-start` readmits the held wave as one set, which it does once every member runs a new process. A wave with a member that the run did not restart stays held, and `router-start` names that member.

To change the checkpoint or the release, change its inputs and run, as [Deploying a new release](../Deploy.md#deploying-a-new-release) describes. The run stops every engine, starts and attests the new wave, and restarts the routers with every engine in placement, with no step by hand. The fleet refuses requests from the moment `engine-inspect` stops the engines until `router-start` passes.

A router of a `narwhal deploy` fleet reads the fleet file and profile store that its `fleet-limits` stage wrote: `runs/deploy/<run-id>/stages/fleet-limits/attempt-<n>/fleet.json` and the files beside it. It does not read `runs/deployment/fleet.json`. A file you edit there is a changed stage output, so the next run reruns `fleet-limits` and every stage after it, and writes the file again. [Activating replacement profiles](#activating-replacement-profiles) restarts the router by hand outside its unit. `narwhal deploy status` then reports the router as gone, and the next run starts it again from the `fleet-limits` fleet.

On Kubernetes, the kubelet restarts a failed engine container and the controller checks the new identity, as [Engine restarts](../deploy/Kubernetes.md#engine-restarts) describes.

The rest of this page is for a fleet whose engines, sidecars and routers you run under your own process manager.

## Restart one engine

This procedure applies when `recovery.engine_restart_policy` is `individual`. On an SGLang fleet, a replacement that changes the engine's [process generation](../Core-Concepts.md#terms) also needs a spare engine outside the fleet for its profiles. [Refresh profiles](#refresh-profiles) describes this. Without a spare, or when the recorded measurement recipe uses `--colocated`, use [Restart an engine wave](#restart-an-engine-wave).

### Drain the engine

Drain `e0` with a 300-second deadline:

```bash
curl -fsS -X POST "$ROUTER_URL/narwhal/lifecycle/drain" \
  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"engines":["e0"],"deadline_s":300}' \
  > "$RUN_DIR/individual-drain-response.json"
```

Repeat until it prints `e0 ready to stop`:

```bash
curl -fsS "$ROUTER_URL/narwhal/lifecycle" \
  > "$RUN_DIR/individual-drained.json"
python3 - "$RUN_DIR/individual-drained.json" <<'PY'
import json
import sys

engine = json.load(open(sys.argv[1]))["engines"]["e0"]
assert engine["ready_to_stop"], engine
assert not engine["accepts_new"], engine
assert engine["resident"] == {"prefill": 0, "decode": 0}, engine
assert engine["old_process_start"] is not None, engine
print("e0 ready to stop")
PY
```

Stop the engine when the check passes.

### Replace the process

Restart the engine from the checkpoint the other members serve, because readmission refuses a different one. To change the checkpoint, drain, restart and readmit every engine as one wave, as in [Restart an engine wave](#restart-an-engine-wave).

1. Restart the engine and its attestation sidecar through their configured process manager.
2. Check that the engine's `/health` returns HTTP 200.
3. Check that `/v1/models` lists the configured model. Check that the engine identity describes the replacement process. On vLLM, check `/version` and `process_start_time_seconds` in `/metrics`. On SGLang, check `/server_info` and the attestation sidecar's `/v1/process`. On TensorRT-LLM, check `/version` and the attestation sidecar's `/v1/process`.
4. Check that the restarted attestation sidecar serves attestation bound to that process.
5. Retain process manager output and new engine and sidecar identities.
6. If the engine's [process generation](../Core-Concepts.md#terms) changed, [activate replacement profiles](#activating-replacement-profiles) while the engine stays excluded.

### Request readmission

Request readmission for `e0`:

```bash
curl -fsS -X POST "$ROUTER_URL/narwhal/lifecycle/readmit" \
  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"engines":["e0"]}' \
  > "$RUN_DIR/individual-readmitted.json"
```

Readmission runs the [readmission checks](../http-api/07-Handoff-and-Lifecycle.md#post-narwhallifecyclereadmit), and `checks` lists each check that passed.

When every check passes, readmission returns HTTP 200 with `accepts_new: true`, and the engine `state` becomes `active`. A failed check returns HTTP 409, and fenced router control during validation returns HTTP 503. Both leave the engine `blocked`.

On HTTP 409, read the cause from `engines.<id>.error` and `checks` in `GET /narwhal/lifecycle`.

Verify the response and retain its checks:

```bash
python3 - "$RUN_DIR/individual-readmitted.json" <<'PY'
import json
import sys

engine = json.load(open(sys.argv[1]))["engines"]["e0"]
assert engine["state"] == "active" and engine["accepts_new"], engine
assert engine["new_process_start"] > engine["old_process_start"], engine
assert {"health", "profile generation", "model", "new process identity", "final health"} <= set(engine["checks"]), engine
assert any(check.startswith("attestation ") for check in engine["checks"]), engine
print("e0 readmitted:", engine["checks"])
PY
```

Fabric checks by engine role:

| Engine role | Expected fabric checks |
| --- | --- |
| Pinned to prefill | `fabric produce to <peer>` |
| Pinned to decode | `fabric consume from <peer>` |
| Unpinned on vLLM or TensorRT-LLM | `fabric produce to <peer>` and `fabric consume from <peer>` |
| Unpinned on SGLang | `fabric produce to <peer>` when its router role is prefill, `fabric consume from <peer>` when it is decode |

Verify placement:

1. Send a routed request.
2. Verify its engine placement and terminal outcome in the [request journal](../telemetry/01-Journal.md#diagnosing-a-request-from-the-journal).

### Recover an unplanned ejection

When an ejected engine's `/health` returns HTTP 200 and its attestation sidecar responds, the router's automatic recovery validates it. When every check passes and the profiles match the running process, the engine returns to placement.

If the engine stays ejected with lifecycle state `active` while its attestation sidecar refuses connections:

1. Start the attestation sidecar through its process manager.
2. Wait for the next recovery probe.

In a Kubernetes engine pod, the kubelet restarts a failed engine container. The pod's attestation sidecar stops when the engine process it serves ends. The kubelet restarts the sidecar, which [captures the new engine container's attestation](../deploy/05-Attest.md#attesting-an-engine-pod) before it serves. Recovery then validates the engine as above.

If a restarted engine on a host shared with other KV-transfer engines logs `waiting for KV peers to release it`:

1. Wait up to 180 seconds for [peer memory release](../concepts/03-Failure-and-State.md#peer-memory-release).
2. Read the engine's release rounds in [`peer_release.<id>`](../http-api/05-Live-State.md#peer_release) from `GET /narwhal/state`.

If a restarted engine on a host shared with other KV-transfer engines fails at startup, read its error. When the error reports free GPU memory below its budget, [restart the engine wave](#restart-an-engine-wave).

If the engine's process generation changed:

1. Wait for lifecycle state `blocked`.
2. [Measure and activate replacement profiles](#activating-replacement-profiles).
3. Request readmission.

If any other check fails:

1. Repair the blocked engine.
2. Request readmission.

### Recover loss of every placement peer

In a fleet with an [`engine_contract`](../configuration/01-Fleet-Schema.md#engine-shape-and-compatibility-contract), one failed member holds the whole wave when every placement peer is lost.

1. Repair the failing check.
2. Request whole-wave readmission:

    ```text
    POST /narwhal/lifecycle/readmit
    {"wave":true}
    ```

When an individual hold has removed the last available peer, promote it to a whole-wave hold and follow [Restarting an engine wave](#restart-an-engine-wave):

```text
POST /narwhal/lifecycle/drain
{"wave":true}
```

## Restart an engine wave

Set `recovery.engine_restart_policy` to `whole_wave` when engine builds share peer state across the fleet.

Under `whole_wave`:

- a confirmed ejection, process change, or identity failure holds the whole wave
- the router's `/ready` returns HTTP 503 until whole-wave readmission completes

### Drain the wave

Drain the wave with a 600-second deadline:

```bash
curl -fsS -X POST "$ROUTER_URL/narwhal/lifecycle/drain" \
  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"wave":true,"deadline_s":600}' \
  > "$RUN_DIR/wave-drain-response.json"
```

Repeat until it prints `wave ready to stop`:

```bash
curl -fsS "$ROUTER_URL/narwhal/lifecycle" > "$RUN_DIR/wave-drained.json"
curl -sS -o "$RUN_DIR/wave-ready-body.txt" -w '%{http_code}\n' \
  "$ROUTER_URL/ready" > "$RUN_DIR/wave-ready-status.txt"
python3 - "$RUN_DIR/wave-drained.json" "$RUN_DIR/wave-ready-status.txt" <<'PY'
import json
import sys

state = json.load(open(sys.argv[1]))
assert open(sys.argv[2]).read().strip() == "503"
assert state["wave"]["active"] and state["wave"]["ready_to_stop"], state
assert not state["router"]["ready"], state
for iid, engine in state["engines"].items():
    assert engine["ready_to_stop"] and not engine["accepts_new"], (iid, engine)
    assert engine["resident"] == {"prefill": 0, "decode": 0}, (iid, engine)
    assert engine["old_process_start"] is not None, (iid, engine)
print("wave ready to stop:", state["wave"]["id"])
PY
```

Stop the engines through their process manager when the check passes.

### Restart the fleet

1. Restart every engine and attestation sidecar from one immutable build with the recorded process manager commands.
2. Retain old and new identities.
3. Repeat the [process replacement](#replace-the-process) checks for every member.
4. When every attestation sidecar serves valid attestation, [activate replacement profiles](#activating-replacement-profiles) for each engine whose process generation changed.

Request whole-wave readmission:

```bash
curl -fsS -X POST "$ROUTER_URL/narwhal/lifecycle/readmit" \
  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"wave":true}' > "$RUN_DIR/wave-readmitted.json"
```

Every wave member returns to placement together when every member passes every [readmission check](#request-readmission).

Verify the completed wave:

```bash
python3 - "$RUN_DIR/wave-readmitted.json" <<'PY'
import json
import sys

state = json.load(open(sys.argv[1]))
assert not state["wave"]["active"] and state["router"]["ready"], state
for iid, engine in state["engines"].items():
    assert engine["state"] == "active" and engine["accepts_new"], (iid, engine)
    assert engine["new_process_start"] > engine["old_process_start"], (iid, engine)
    assert {"health", "profile generation", "model", "new process identity", "final health"} <= set(engine["checks"]), (iid, engine)
    assert any(check.startswith("attestation ") for check in engine["checks"]), (iid, engine)
    print(iid, engine["checks"])
PY
curl -fsS -o /dev/null "$ROUTER_URL/ready"
```

Check each member's fabric checks against its role in the fabric checks table under [Request readmission](#request-readmission).

If readmission fails:

1. Read each member's `error` and `checks` from `GET /narwhal/lifecycle`.
2. Repair the failure.
3. Request whole-wave readmission again.

### Recover an unplanned whole-wave hold

Drain the wave before replacing any process during an unplanned whole-wave hold.

Save the initial hold state:

```bash
curl -fsS "$ROUTER_URL/narwhal/lifecycle" > "$RUN_DIR/unplanned-hold.json"
python3 - "$RUN_DIR/unplanned-hold.json" <<'PY'
import json
import sys

state = json.load(open(sys.argv[1]))
assert state["wave"]["active"] and not state["router"]["ready"], state
assert all(not engine["accepts_new"] for engine in state["engines"].values()), state
for iid, engine in state["engines"].items():
    print(iid, engine["old_process_start"], engine["error"])
PY
```

Request the drain and save its response:

```bash
curl -sS -o "$RUN_DIR/unplanned-drain.json" -w '%{http_code}\n' \
  -X POST "$ROUTER_URL/narwhal/lifecycle/drain" \
  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN" \
  -H 'content-type: application/json' \
  -d '{"wave":true,"deadline_s":600}' \
  > "$RUN_DIR/unplanned-drain-status.txt"
python3 - "$RUN_DIR/unplanned-drain.json" <<'PY'
import json
import sys

state = json.load(open(sys.argv[1]))
print("drain error:", state["error"])
for iid, engine in state["engines"].items():
    print(iid, engine["old_process_start"], engine["error"])
PY
```

In the response, `engines.<id>.old_process_start` holds the process start recorded by this drain.

When the drain records every identity, it returns HTTP 200 with each member's `old_process_start`. Verify `wave.ready_to_stop` and follow [Restarting the fleet](#restart-the-fleet).

When an identity read fails, the drain returns HTTP 503 with `old_process_start` set to `null` for that member. Repair the identity read and retry the [wave drain](#drain-the-wave).

If an engine stopped during identity collection:

1. Start that engine through its process manager during the whole-wave hold.
2. Wait for its process identity endpoints to answer.
3. Retry the [wave drain](#drain-the-wave).
4. Repeat the drain check until `wave.ready_to_stop = true`.
5. [Restart the fleet](#restart-the-fleet), including every process started for identity collection.
6. Request whole-wave readmission.

## Activating replacement profiles

Prerequisites:

- healthy replacement processes and attestation sidecars on hold
- routed requests finished before profiling, preflight, or router replacement
- a shell on the router host, in the environment and working directory of the router's current launch

If the run directory is on another host:

1. Copy it to the router host.
2. Set `RUN_DIR` and `ROUTER_URL` to a path and address that work from the router host.

For a warm standby router:

1. Stop it through its process manager before replacing the active router.
2. Restart it with the same final profile store after readmission.

### Refresh profiles

[Re-profile the replaced engines and merge their rows into the current store](../deploy/06-Profile-and-Preflight.md#reusing-or-repeating-profiles) with the recorded measurement recipe.

On an SGLang fleet, the sweep also switches a peer of each replaced engine, chosen as [SGLang pairs](../cli/Profile.md#sglang-pairs) describes. The router must hold both engines or have neither in its fleet, as [Router drain check](../cli/Profile.md#router-drain-check) describes. After [Restart an engine wave](#restart-an-engine-wave), the router holds every engine, so profile with `--router-url "$ROUTER_URL"` and the fleet file. After [Restart one engine](#restart-one-engine), the router holds only the replaced engine and refuses to drain a second one. Pair the replaced engine with a spare engine outside the fleet. A recipe recorded with `--colocated` takes the peers from the replaced engine's own `shared_device` group. No spare can stand in there, so the recipe needs the whole-wave route. Otherwise:

1. Start a spare engine and its attestation sidecar under the fleet's engine contract, as in [Start the engine](08-Joining-and-Removing-Engines.md#start-the-engine). The spare must reach `e0` over the KV fabric, as a member does.
2. Write the spare's entry, with the spare's URLs:

    ```bash
    cat > "$RUN_DIR/spare.json" <<'JSON'
    {
      "iid": "spare",
      "url": "http://spare:8000",
      "attestation_url": "http://spare:8010/v1/attestation",
      "role": "decode"
    }
    JSON
    ```

3. Write a profiling fleet file that lists the spare right after `e0`, and a limits file that adds the spare's `runtime.max_sequences`, here `256`:

    ```bash
    python3 - runs/deployment/fleet.json runs/deployment/profiling-limits.json e0 \
      "$RUN_DIR/spare.json" 256 "$RUN_DIR" <<'PY'
    import json
    import sys

    fleet, limits = json.load(open(sys.argv[1])), json.load(open(sys.argv[2]))
    spare = json.load(open(sys.argv[4]))
    ids = [engine["iid"] for engine in fleet["engines"]]
    fleet["engines"].insert(ids.index(sys.argv[3]) + 1, spare)
    limits["engines"][spare["iid"]] = int(sys.argv[5])
    for name, document in (("profile-fleet.json", fleet), ("profiling-limits.json", limits)):
        with open(f"{sys.argv[6]}/{name}", "w") as out:
            json.dump(document, out, indent=2)
            out.write("\n")
    PY
    .venv/bin/narwhal config validate --fleet "$RUN_DIR/profile-fleet.json"
    ```

4. Profile `e0` with the recorded sweep options:

    ```bash
    .venv/bin/narwhal-profile --fleet "$RUN_DIR/profile-fleet.json" \
      --limits "$RUN_DIR/profiling-limits.json" \
      --prefill-lens 1024,1300,2300,4096,4300,8192,8300,12300 \
      --decode-input-lens 512,4096,8192 \
      --only e0 --router-url "$ROUTER_URL" --out "$RUN_DIR/profiles-e0.json"
    ```

    The profiler prints `router <url> has no member with the ID or URL of: spare`.

5. Merge `$RUN_DIR/profiles-e0.json` into the current store with `runs/deployment/fleet.json`, as [Reusing or repeating profiles](../deploy/06-Profile-and-Preflight.md#reusing-or-repeating-profiles) describes, and stop the spare engine and its sidecar.

Without a spare engine, or with a `--colocated` recipe, replace the engine through [Restart an engine wave](#restart-an-engine-wave) instead. The router refuses a whole-wave drain while it holds one engine, so choose the wave before you drain.

### Prepare the activation configuration

Set `FLEET` to the current fleet file and `FRESH_PROFILES` to the complete profile store for the current processes, with every shared-GPU role variant the original fleet requires. Replace both example paths:

```bash
FLEET='config/fleet.production.json'
FRESH_PROFILES='runs/replacement/profiles.json'
ACTIVATION_FLEET="$RUN_DIR/fleet-activation.json"
```

Write the activation fleet file:

```bash
python3 - "$FLEET" "$FRESH_PROFILES" "$RUN_DIR" <<'PY'
import json
import sys
from pathlib import Path

source, profiles, run = map(Path, sys.argv[1:])
fleet = json.loads(source.read_text())
assert profiles.is_file(), profiles
fleet.setdefault("profiles", {})["path"] = str(profiles.resolve())
fleet.setdefault("recovery", {})["state_path"] = str((run / "resume-state.json").resolve())
with (run / "fleet-activation.json").open("x") as output:
    json.dump(fleet, output, indent=2)
    output.write("\n")
PY
```

The activation fleet file keeps `engines` unchanged and sets `profiles.path` to `FRESH_PROFILES` and `recovery.state_path` to `$RUN_DIR/resume-state.json`. Resume reads a state handoff with `schema_version` 2, the version this release writes. It refuses the version 1 handoff of a 0.13.0 router.

### Run full preflight

Run full preflight on the idle fleet:

```bash
narwhal-check --fleet "$ACTIVATION_FLEET" > "$RUN_DIR/activation-preflight.log" 2>&1
```

If the log reports `process differs from first-token calibration`:

1. [Recalibrate the first-token deadline](../deploy/06-Profile-and-Preflight.md#reusing-or-repeating-the-calibration).
2. Set `engine.first_token_calibration_path` in `$FLEET` and `$ACTIVATION_FLEET` to the new artifact.
3. Run full preflight again.

When the command exits 0, keep the log, profiles, and sample files.

### Capture the held state

Capture the state handoff:

```bash
curl -fsS "$ROUTER_URL/narwhal/state" > "$RUN_DIR/activation-idle.json"
python3 - "$RUN_DIR/activation-idle.json" <<'PY'
import json
import sys

state = json.load(open(sys.argv[1]))
assert state["admission"]["inflight"] == 0, state["admission"]
PY
curl -fsS "$ROUTER_URL/narwhal/handoff" > "$RUN_DIR/activation-handoff.json"
python3 - "$ACTIVATION_FLEET" "$RUN_DIR/activation-handoff.json" <<'PY'
import json
import sys
from pathlib import Path

fleet = json.load(open(sys.argv[1]))
saved = Path(sys.argv[2])
handoff = json.loads(saved.read_text())
assert handoff["schema"] == "narwhal.handoff" and handoff["schema_version"] == 2
assert set(handoff["engines"]) == {engine["iid"] for engine in fleet["engines"]}
assert handoff["model"] == fleet["model"]
lifecycle = handoff["lifecycle"]
policy = fleet.get("recovery", {}).get("engine_restart_policy", "individual")
assert lifecycle["engine_restart_policy"] == policy
held = [row for row in lifecycle["records"] if row["state"] != "active"]
assert held, "no lifecycle hold to resume"
for row in held:
    assert row["state"] != "validating", row
    if row["restart_required"]:
        assert row["old_process_start"] is not None, row
with Path(fleet["recovery"]["state_path"]).open("xb") as output:
    output.write(saved.read_bytes())
print("saved holds:", [row["iid"] for row in held])
PY
```

Keep `activation-handoff.json` as pre-restart evidence. `resume-state.json` is the copy the replacement router reads and updates.

### Restart the router with resume enabled

1. Stop the old router through its process manager.
2. Wait for that process to exit.
3. Start the replacement through the process manager with `--fleet "$ACTIVATION_FLEET" --resume` and the router's existing serving options.

A standalone router on the default loopback bind and port starts with:

```bash
narwhal-serve --fleet "$ACTIVATION_FLEET" --resume \
  --host 127.0.0.1 --port 8000 --journal "$RUN_DIR/router-activation.jsonl"
```

Startup requires these to match the live process generation:

- the loaded profiles
- the engine attestation
- the first-token calibration artifact, when `engine.first_token_calibration_path` is set

### Verify the hold before readmission

Set the same `ROUTER_URL` and `RUN_DIR` in another terminal.

Compare the resumed holds with the handoff:

```bash
curl -fsS "$ROUTER_URL/narwhal/lifecycle" > "$RUN_DIR/activation-resumed.json"
python3 - "$RUN_DIR/activation-handoff.json" "$RUN_DIR/activation-resumed.json" <<'PY'
import json
import sys

saved = json.load(open(sys.argv[1]))["lifecycle"]
live = json.load(open(sys.argv[2]))
assert live["engine_restart_policy"] == saved["engine_restart_policy"]
assert live["wave"]["id"] == saved["wave_id"]
for before in saved["records"]:
    if before["state"] == "active":
        continue
    after = live["engines"][before["iid"]]
    assert after["state"] != "active" and not after["accepts_new"], after
    assert after["old_process_start"] == before["old_process_start"], after
    assert after["restart_required"] == before["restart_required"], after
if saved["wave_id"]:
    assert live["wave"]["active"] and not live["router"]["ready"], live
print("lifecycle holds and drain identities preserved")
PY
```

During an individual hold, `/ready` returns HTTP 200 and the held engine reports `accepts_new: false`.

Complete the activation:

1. Request [individual readmission](#request-readmission) or [whole-wave readmission](#restart-the-fleet).
2. Verify the readmission checks and a routed request.
3. Reopen external admission.

## Detect process replacement

When `recovery.liveness_every` is above `0`, a liveness sweep runs every `recovery.liveness_every * controller.monitor_interval_s` seconds. `recovery.liveness_every` defaults to `10` and must be above `0` under `whole_wave`. `0` stops the health probes that eject an engine. A fleet with an `engine_contract` still checks process identities every 10 monitor intervals, `10 * controller.monitor_interval_s` seconds, and ejects no engine for a silent `/health`.

The sweep probes `/health` on each engine that is not ejected or draining. The router ejects an engine whose `/health` stays silent after `recovery.liveness_misses` consecutive sweeps (default `2`). In a fleet with an `engine_contract`, one refused connection, on the sweep or on any request, takes the engine out of placement at once, and so does a new connection whose process start is not the attested one. The process behind the address may have changed. It counts as one miss, not an ejection, so it does not start a restart wave. The next sweep that gets a 200 attests the engine again. The engine gets the engine key or any request only after that.

In a fleet with an [`engine_contract`](../configuration/01-Fleet-Schema.md#engine-shape-and-compatibility-contract), the sweep also checks each engine that answered. The router ejects the engine with cause `process_identity` when one of these checks fails:

- the engine identity: `/version` and `process_start_time_seconds` on vLLM, `/server_info` and the sidecar's process start on SGLang, or `/version` and the sidecar's process start on TensorRT-LLM
- the process-bound attestation and loaded profile bindings
- the process start against the accepted identity
