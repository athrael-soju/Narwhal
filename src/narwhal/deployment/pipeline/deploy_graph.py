"""Stage graph of `narwhal deploy`: scopes, stages and the facts that rerun them."""

from __future__ import annotations

from .graph import INPUT, LIVE, PRODUCT, Fact, Gate, Relation, Rerun, Scope, Stage, StageGraph

TRIAL_STAGE = "trial"

WORKSTATION = "W"
HOST = "H"
ENGINE = "E"
GROUP = "G"
EDGE = "X"
ROUTER = "R"

CACHE_CAPTURE = "cache_capture"
TRANSFER_MEASUREMENT = "transfer_measurement"
ROUTER_PAIR = "router_pair"
MODEL_FETCH = "model_fetch"
CAPABILITIES = {
    CACHE_CAPTURE: "backends that capture the live cache layout",
    TRANSFER_MEASUREMENT: "backends whose KV handoffs are measured",
    ROUTER_PAIR: "fleets with a standby router",
    MODEL_FETCH: "runs with a model source",
}

DISCOVER = Gate(1, "Discover")
INSTALL = Gate(2, "Install")
VALIDATE_ENGINES = Gate(3, "Validate engines")
QUALIFY_FABRIC = Gate(4, "Qualify fabric")
ATTEST = Gate(5, "Attest")
PROFILE_AND_PREFLIGHT = Gate(6, "Profile and preflight")
SERVE_AND_MEASURE = Gate(7, "Serve and measure")

_HOST_COMMAND = "troubleshooting/deploy.md#a-command-on-a-host-fails"
PAGES = {
    "access": _HOST_COMMAND,
    "images": "troubleshooting/deploy.md#images-refuses-a-host",
    "model": "deploy/ssh.md#configure-the-checkpoint-source",
    "discover": _HOST_COMMAND,
    "roles": _HOST_COMMAND,
    "engine-inspect": _HOST_COMMAND,
    "engine-prepare": _HOST_COMMAND,
    "engine-check": _HOST_COMMAND,
    "engine-start": _HOST_COMMAND,
    "engine-probe": _HOST_COMMAND,
    "cache-capture": "deploy/fabric.md#choose-the-source-of-the-cache-geometry",
    "transfer-measure": "deploy/fabric.md#measure-the-kv-handoffs",
    "cache-groups": "deploy/fabric.md#derive-the-cache-groups",
    "fabric-budget": "deploy/fabric.md#qualify-the-edges",
    "fabric-edge": "troubleshooting/deploy.md#fabric-edge-measures-below-the-budget",
    "fleet-inventory": _HOST_COMMAND,
    "attest-capture": _HOST_COMMAND,
    "sidecar-start": _HOST_COMMAND,
    "sidecar-verify": _HOST_COMMAND,
    "finalize-fleet": _HOST_COMMAND,
    "profile": "measure/profiling.md#profile-every-engine",
    "calibrate": "measure/preflight.md#calibrate-the-first-token-deadline",
    "fleet-limits": "measure/preflight.md#set-the-deadline",
    "preflight": "measure/preflight.md#run-preflight",
    "witness-start": "troubleshooting/deploy.md#witness-start-cannot-read-the-lease",
    "router-start": "troubleshooting/deploy.md#router-start-finds-no-router-in-control",
    "load-balancer": "troubleshooting/deploy.md#load-balancer-does-not-start",
    "monitoring": "observe/monitoring.md#monitor-a-fleet-on-ssh-hosts",
    "trial": "measure/capacity-trial.md#run-the-trial-stage",
}

_RUN_ENGINES = "Preparing, checking, and starting each engine"
_ACCESS = "Running discovery and access checks"


def _stage(
    name: str,
    scope: str,
    gate: Gate,
    section: str,
    after: tuple[str, ...] = (),
    produces: tuple[str, ...] = (),
    capability: str | None = None,
    reusable: bool = False,
    concurrent: bool = False,
) -> Stage:
    return Stage(
        name,
        scope,
        section,
        PAGES[name],
        after,
        produces,
        capability,
        reusable,
        concurrent,
        gate,
    )


SCOPES = (
    Scope(WORKSTATION, "workstation", "Once per run, on the management workstation", single=True),
    Scope(HOST, "host", "Once for each host in the inventory"),
    Scope(ENGINE, "engine", "Once for each engine role, on its engine host"),
    Scope(GROUP, "cache group", "Once for each cache-equivalence group"),
    Scope(EDGE, "edge", "Once for each directed edge between engine hosts"),
    Scope(ROUTER, "router host", "Once for each router host"),
)

RELATIONS = (
    Relation("group", ENGINE, GROUP, "the engine's cache group"),
    Relation("group_edges", ENGINE, EDGE, "every edge leaving a host of the engine's group"),
)

STAGES = (
    _stage("access", HOST, DISCOVER, _ACCESS, concurrent=True),
    _stage(
        "images",
        HOST,
        INSTALL,
        "Pulling the release images",
        ("access",),
        ("host_images",),
        concurrent=True,
    ),
    _stage(
        "model",
        WORKSTATION,
        DISCOVER,
        "Fetching the checkpoint",
        ("images",),
        ("staged_model",),
        capability=MODEL_FETCH,
    ),
    _stage("discover", WORKSTATION, DISCOVER, _ACCESS, ("images", "model"), ("topology",)),
    _stage(
        "roles",
        HOST,
        INSTALL,
        "Copying the role files",
        ("discover",),
        ("role_files",),
        concurrent=True,
    ),
    _stage(
        "engine-inspect",
        ENGINE,
        VALIDATE_ENGINES,
        "Inspecting every engine host",
        ("roles",),
        concurrent=True,
    ),
    _stage(
        "engine-prepare",
        ENGINE,
        VALIDATE_ENGINES,
        _RUN_ENGINES,
        ("engine-inspect",),
        ("launch",),
        concurrent=True,
    ),
    _stage(
        "engine-check", ENGINE, VALIDATE_ENGINES, _RUN_ENGINES, ("engine-prepare",), concurrent=True
    ),
    _stage(
        "engine-start",
        ENGINE,
        VALIDATE_ENGINES,
        _RUN_ENGINES,
        ("engine-check",),
        ("engine_identity",),
        concurrent=True,
    ),
    _stage(
        "engine-probe",
        ENGINE,
        VALIDATE_ENGINES,
        "Proving the live HTTP process",
        ("engine-start",),
        concurrent=True,
    ),
    _stage(
        "cache-capture",
        ENGINE,
        VALIDATE_ENGINES,
        "Capturing the live cache layout",
        ("engine-probe",),
        ("cache_geometry",),
        capability=CACHE_CAPTURE,
        concurrent=True,
    ),
    _stage(
        "transfer-measure",
        ENGINE,
        QUALIFY_FABRIC,
        "Measuring KV handoffs",
        ("engine-probe",),
        ("handoff_geometry",),
        capability=TRANSFER_MEASUREMENT,
    ),
    _stage(
        "cache-groups",
        WORKSTATION,
        VALIDATE_ENGINES,
        "Deriving cache-equivalence groups",
        ("discover", "cache-capture", "transfer-measure"),
    ),
    _stage("fabric-budget", GROUP, QUALIFY_FABRIC, "Building the source budget", ("cache-groups",)),
    _stage(
        "fabric-edge",
        EDGE,
        QUALIFY_FABRIC,
        "Binding each sample to a directed route",
        ("fabric-budget",),
        ("link",),
    ),
    _stage(
        "fleet-inventory",
        ROUTER,
        ATTEST,
        "Checking the router inventory",
        ("roles",),
        concurrent=True,
    ),
    _stage(
        "attest-capture",
        ENGINE,
        ATTEST,
        "Capturing the attestation",
        ("fabric-edge", "fleet-inventory"),
        ("binding", "engine_contract"),
        concurrent=True,
    ),
    _stage(
        "sidecar-start",
        ENGINE,
        ATTEST,
        "Starting the sidecar",
        ("attest-capture",),
        ("sidecar_identity",),
        concurrent=True,
    ),
    _stage(
        "sidecar-verify",
        ENGINE,
        ATTEST,
        "Verifying the sidecar",
        ("sidecar-start",),
        concurrent=True,
    ),
    _stage(
        "finalize-fleet",
        ROUTER,
        ATTEST,
        "Finalizing the fleet contract",
        ("sidecar-verify",),
        concurrent=True,
    ),
    _stage(
        "profile",
        WORKSTATION,
        PROFILE_AND_PREFLIGHT,
        "Profiling idle engines",
        ("finalize-fleet",),
        reusable=True,
    ),
    _stage(
        "calibrate",
        WORKSTATION,
        PROFILE_AND_PREFLIGHT,
        "Calibrating the first-token deadline",
        ("profile",),
        reusable=True,
    ),
    _stage(
        "fleet-limits",
        WORKSTATION,
        PROFILE_AND_PREFLIGHT,
        "Reusing or repeating the calibration",
        ("calibrate",),
    ),
    _stage("preflight", ROUTER, PROFILE_AND_PREFLIGHT, "Running preflight", ("fleet-limits",)),
    _stage(
        "witness-start",
        WORKSTATION,
        SERVE_AND_MEASURE,
        "Starting the lease witness",
        ("roles",),
        ("witness_identity",),
        capability=ROUTER_PAIR,
    ),
    _stage(
        "router-start",
        ROUTER,
        SERVE_AND_MEASURE,
        "Starting the router pair",
        ("preflight", "witness-start"),
        ("router_identity",),
    ),
    _stage(
        "load-balancer",
        WORKSTATION,
        SERVE_AND_MEASURE,
        "Starting the load balancer",
        ("router-start",),
        ("load_balancer_identity",),
        capability=ROUTER_PAIR,
    ),
    _stage(
        "monitoring",
        WORKSTATION,
        SERVE_AND_MEASURE,
        "Starting the monitoring stack",
        ("load-balancer",),
        ("monitoring_identity",),
    ),
    _stage(
        "trial",
        WORKSTATION,
        SERVE_AND_MEASURE,
        "Running the initial capacity trial",
        ("monitoring",),
    ),
)


def _reruns(*names: str) -> tuple[Rerun, ...]:
    return tuple(Rerun(name) for name in names)


def _onward(name: str) -> Rerun:
    return Rerun(name, onward=True)


_SERVING = ("preflight", "router-start", "trial")
_GEOMETRY_RERUNS = (
    Rerun("cache-groups"),
    Rerun("fabric-budget", via="group"),
    Rerun("fabric-edge", via="group_edges"),
)

FACTS = (
    Fact(
        "access",
        INPUT,
        WORKSTATION,
        "SSH credentials, jump host or expected host keys",
        "The hosts that have a password, `spec.ssh.jump` and the SHA-256 of the "
        "`spec.ssh.knownHosts` file",
        _reruns("access"),
    ),
    Fact(
        "destinations",
        INPUT,
        WORKSTATION,
        "SSH destination or engines of an engine host",
        "Each engine host's SSH destination and engine roles",
        (Rerun("access"), Rerun("images"), Rerun("model"), _onward("discover")),
    ),
    Fact(
        "router_hosts",
        INPUT,
        WORKSTATION,
        "Router, load balancer or witness host, or its SSH destination",
        "The SSH destination and roles of each host that runs a router, the load balancer or "
        "the witness",
        _reruns(
            "access",
            "images",
            "discover",
            "roles",
            "fleet-inventory",
            "finalize-fleet",
            "fleet-limits",
            "preflight",
            "witness-start",
            "router-start",
            "load-balancer",
            "monitoring",
            "trial",
        ),
    ),
    Fact(
        "discovery",
        INPUT,
        WORKSTATION,
        "Hardware, model, image, checkpoint, launch policy, route or transport",
        "The engine, model, port, fabric interface and launch fields of the fleet file, the "
        "live image ID and the checkpoint tree digest",
        (_onward("discover"),),
    ),
    Fact(
        "model",
        INPUT,
        WORKSTATION,
        "Model source, revision or endpoint, or the checkpoint's digest or directory",
        "`spec.engines.model.fetch` without its token, `spec.engines.model.treeSha256`, and "
        "each engine's model directory",
        _reruns("model"),
    ),
    Fact(
        "staged_model",
        LIVE,
        WORKSTATION,
        "Staged checkpoint changed or removed on an engine host",
        "The file status fingerprint of each engine host's model directory",
        (Rerun("model"), _onward("discover")),
    ),
    Fact(
        "topology",
        PRODUCT,
        WORKSTATION,
        "Topology that discover derived",
        "Each engine's host, GPU IDs, ports, fabric interface and transport, the source of each "
        "derived value and, for remote direct memory access (RDMA), the host channel adapter "
        "(HCA) port, the global identifier (GID) index and the mode of RDMA over Converged "
        "Ethernet (RoCE)",
        (_onward("roles"),),
    ),
    Fact(
        "release",
        INPUT,
        WORKSTATION,
        "Release version or manifest digest",
        "`spec.release.version` and `spec.release.manifestSha256`, whose SHA-256 each role "
        "environment records as `NARWHAL_DEPLOYMENT_REVISION`",
        (Rerun("images", onward=True, besides=("profile", "calibrate")),),
    ),
    Fact(
        "host_images",
        LIVE,
        HOST,
        "Release image removed from a host",
        "The image ID of each release image the host runs",
        _reruns("images"),
    ),
    Fact(
        "role_files",
        LIVE,
        HOST,
        "Role file missing on a host",
        "Paths of the role files copied to this host",
        _reruns("roles"),
    ),
    Fact(
        "slo",
        INPUT,
        WORKSTATION,
        "SLO targets, router overhead, or the router's controller, serving and recovery settings",
        "`slo.ttft_s`, `slo.tpot_s`, `slo.router_overhead_s`, and the `controller`, `serving` "
        "and `recovery` sections the fleet file sets",
        _reruns("fleet-limits", *_SERVING),
    ),
    Fact(
        "deadline_margin",
        INPUT,
        WORKSTATION,
        "First-token deadline margin",
        "The margin above the calibrated first-token candidate",
        _reruns("fleet-limits", *_SERVING),
    ),
    Fact(
        "profiling",
        INPUT,
        WORKSTATION,
        "Profiling sweep, warmup, fit limits or prefill on decode",
        "The prefill and decode sweep lengths, the decode concurrency and repeats, the warmup "
        "requests, the `profiles` fit limits and whether `serving.prefill_on_decode` is on",
        _reruns("profile", "fleet-limits", *_SERVING),
    ),
    Fact(
        "profile_method",
        INPUT,
        WORKSTATION,
        "Profiling method version",
        "The method version of `narwhal-profile`",
        _reruns("profile", "fleet-limits", *_SERVING),
    ),
    Fact(
        "calibration_method",
        INPUT,
        WORKSTATION,
        "First-token calibration method version",
        "The method version of first-token calibration",
        _reruns("calibrate", "fleet-limits", *_SERVING),
    ),
    Fact(
        "container_mounts",
        INPUT,
        WORKSTATION,
        "Container mounts of the installed Narwhal version",
        "Narwhal hashes the container mount options (`-v`, `--volume`, `--tmpfs` and `--mount`) "
        "for the router, witness and sidecar, together with the events directory prefix. It "
        "substitutes placeholders for host paths. The installed Narwhal version determines "
        "these values. Changing `spec.release` alone does not change this fact",
        _reruns("witness-start", "sidecar-start", "router-start"),
    ),
    Fact(
        "calibration",
        INPUT,
        WORKSTATION,
        "First-token calibration inputs",
        "The input tokens, samples and observation timeout",
        _reruns("calibrate", "fleet-limits", *_SERVING),
    ),
    Fact(
        "fabric_workload",
        INPUT,
        WORKSTATION,
        "Fabric budget workload",
        "The prompt tokens, handoffs per second, burst, transfer budget and headroom",
        (
            Rerun("transfer-measure", note="when the prompt tokens change"),
            *_reruns("fabric-budget", "fabric-edge"),
        ),
    ),
    Fact(
        "fabric_test",
        INPUT,
        WORKSTATION,
        "Fabric test settings",
        "The test port, and each engine's RDMA GID index and RoCE mode",
        _reruns("fabric-edge"),
    ),
    Fact(
        "router",
        INPUT,
        WORKSTATION,
        "Router pair settings",
        "Both routers' origins, the load balancer's origin, the witness's origin, and the "
        "HAProxy image",
        _reruns("witness-start", "router-start", "load-balancer", "monitoring", "trial"),
    ),
    Fact(
        "monitoring",
        INPUT,
        WORKSTATION,
        "Monitoring settings",
        "The Prometheus and Grafana listen addresses, the fleet name, the Alertmanager URL and "
        "the GPU exporter port",
        _reruns("monitoring"),
    ),
    Fact(
        "role_settings",
        INPUT,
        WORKSTATION,
        "Router or monitoring setting in the router role files",
        "The primary router's origin, `spec.ssh.monitoring.targetsUrl`, the fleet name, the "
        "Alertmanager URL and the Prometheus and Grafana listen addresses",
        _reruns("roles"),
    ),
    Fact(
        "trial",
        INPUT,
        WORKSTATION,
        "Trial workload, rates, request count or thresholds",
        "The SHA-256 of the `--trial` file",
        (Rerun("trial", note="from a drained router"),),
    ),
    Fact(
        "launch",
        LIVE,
        ENGINE,
        "Launch directory whose recorded engine has stopped",
        "The launch directory and the SHA-256 of its `launch.json`",
        _reruns("engine-check", "engine-start"),
    ),
    Fact(
        "engine_identity",
        LIVE,
        ENGINE,
        "Engine process restarted",
        "The container ID and start time, or the PID, boot ID and start ticks",
        (
            *_reruns(
                "engine-probe",
                "cache-capture",
                "transfer-measure",
                "attest-capture",
                "sidecar-start",
                "sidecar-verify",
                "finalize-fleet",
                "preflight",
            ),
            Rerun("router-start", note="to readmit the engine to a router that still runs"),
        ),
    ),
    Fact(
        "cache_geometry",
        PRODUCT,
        ENGINE,
        "Engine cache geometry",
        "The SHA-256 of `cache-layout.json` without `plan_sha256`, which identifies its launch "
        "directory's plan",
        _GEOMETRY_RERUNS,
    ),
    Fact(
        "handoff_geometry",
        PRODUCT,
        ENGINE,
        "Measured KV handoff size of an engine",
        "The SHA-256 of the engine's `transfer.json` handoff measurement",
        _GEOMETRY_RERUNS,
    ),
    Fact(
        "link",
        LIVE,
        EDGE,
        "Fabric route of a directed edge",
        "The link fingerprint: roles, addresses, interfaces, both live routes, transport, "
        "tool version and test parameters",
        _reruns("fabric-edge", "calibrate", "fleet-limits", *_SERVING),
    ),
    Fact(
        "binding",
        PRODUCT,
        ENGINE,
        "Attested binding digest of an engine",
        "The `launch_digest`, or the `attestation_digest` when the attestation has no launch "
        "evidence",
        _reruns("profile", "calibrate", "fleet-limits", *_SERVING),
    ),
    Fact(
        "engine_contract",
        PRODUCT,
        ENGINE,
        "Engine contract fields of an engine",
        "The `EngineContract` fields of its attestation",
        (
            Rerun("attest-capture", every=True),
            *_reruns("finalize-fleet", "profile", "calibrate", "fleet-limits", *_SERVING),
        ),
    ),
    Fact(
        "sidecar_identity",
        LIVE,
        ENGINE,
        "Attestation sidecar restarted",
        "The sidecar's recorded process identity",
        _reruns("sidecar-start", "sidecar-verify", "finalize-fleet"),
    ),
    Fact(
        "router_identity",
        LIVE,
        ROUTER,
        "Router restarted",
        "The router's recorded process identity",
        _reruns("router-start"),
    ),
    Fact(
        "witness_identity",
        LIVE,
        WORKSTATION,
        "Lease witness restarted",
        "The witness's recorded process identity",
        _reruns("witness-start"),
    ),
    Fact(
        "load_balancer_identity",
        LIVE,
        WORKSTATION,
        "Load balancer restarted",
        "The HAProxy container ID and start time",
        _reruns("load-balancer"),
    ),
    Fact(
        "monitoring_identity",
        LIVE,
        WORKSTATION,
        "Monitoring container stopped or replaced",
        "The container ID of each monitoring service",
        _reruns("monitoring"),
    ),
)

DEPLOY_GRAPH = StageGraph(SCOPES, RELATIONS, STAGES, FACTS)
