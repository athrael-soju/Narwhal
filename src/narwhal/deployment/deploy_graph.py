"""The stage graph of a fleet deployment, from host access to the capacity trial.

`docs/Deploy.md` renders its stage and rerun tables from `DEPLOY_GRAPH` through
`tools/maintenance/stage_graph_doc.py`, and a unit test fails when the two differ. The
`narwhal deploy --target local` graphs in `dev_graph.py` take their shared stages'
definitions from here.
"""

from __future__ import annotations

from .graph import INPUT, LIVE, PRODUCT, Fact, Relation, Rerun, Scope, Stage, StageGraph

WORKSTATION = "W"
HOST = "H"
ENGINE = "E"
GROUP = "G"
EDGE = "X"
ROUTER = "R"

# Engine capabilities. Each is named as the `launch_engine.backend` function that finds it on
# a backend's launcher. They are engines that capture the live cache layout, and engines whose
# KV handoffs are measured instead.
CACHE_CAPTURE = "cache_capture"
TRANSFER_MEASUREMENT = "transfer_measurement"
# A fleet capability: a standby router, so the fleet has a lease and a load balancer.
ROUTER_PAIR = "router_pair"
# A run capability: a model source, from which the run fetches and stages the checkpoint.
MODEL_FETCH = "model_fetch"
# What each capability means where no installed backend names it.
CAPABILITIES = {
    CACHE_CAPTURE: "backends that capture the live cache layout",
    TRANSFER_MEASUREMENT: "backends whose KV handoffs are measured",
    ROUTER_PAIR: "fleets with a standby router",
    MODEL_FETCH: "runs with a model source",
}

_DISCOVER = "deploy/01-Discover.md"
_INSTALL = "deploy/02-Install.md"
_ENGINES = "deploy/03-Validate-Engines.md"
_FABRIC = "deploy/04-Qualify-Fabric.md"
_ATTEST = "deploy/05-Attest.md"
_PROFILE = "deploy/06-Profile-and-Preflight.md"
_SERVE = "deploy/07-Serve-and-Measure.md"

_RUN_ENGINES = "Preparing, checking, and starting each engine"
_ACCESS = "Running discovery and access checks"


def _section(page: str, title: str) -> tuple[str, str]:
    anchor = "".join(c for c in title.lower() if c.isalnum() or c in " -").replace(" ", "-")
    return title, f"{page}#{anchor}"


def _stage(
    name: str,
    scope: str,
    page: str,
    title: str,
    after: tuple[str, ...] = (),
    produces: tuple[str, ...] = (),
    capability: str | None = None,
    reusable: bool = False,
    concurrent: bool = False,
) -> Stage:
    section, link = _section(page, title)
    return Stage(name, scope, section, link, after, produces, capability, reusable, concurrent)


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
    # Stages marked concurrent run their instances at once, up to `run --concurrency`. Each
    # instance works on its own host or engine, reads no other instance's output and measures
    # nothing that another instance could disturb.
    _stage("access", HOST, _DISCOVER, _ACCESS, concurrent=True),
    # Every later host step runs from the release's host image, which this stage pulls and
    # checks, so a host needs Docker and its accelerator runtime, not Python.
    _stage(
        "images",
        HOST,
        _INSTALL,
        "Pulling the release images",
        ("access",),
        ("host_images",),
        concurrent=True,
    ),
    # The checkpoint, fetched once and staged on every engine host, when a source is named.
    _stage(
        "model",
        WORKSTATION,
        _DISCOVER,
        "Fetching the checkpoint",
        ("images",),
        ("staged_model",),
        capability=MODEL_FETCH,
    ),
    # Discovery derives the topology the fleet leaves out: each engine's GPUs, ports, fabric
    # interface, HCA port and transport.
    _stage("discover", WORKSTATION, _DISCOVER, _ACCESS, ("images", "model"), ("topology",)),
    # Each host's role files, written from discovery's configuration.
    _stage("roles", HOST, _INSTALL, "Copying the role files", ("discover",), concurrent=True),
    # Each engine's inspection checks only its own GPUs, devices and ports.
    _stage(
        "engine-inspect",
        ENGINE,
        _ENGINES,
        "Inspecting every engine host",
        ("roles",),
        concurrent=True,
    ),
    _stage(
        "engine-prepare",
        ENGINE,
        _ENGINES,
        _RUN_ENGINES,
        ("engine-inspect",),
        ("launch",),
        concurrent=True,
    ),
    _stage("engine-check", ENGINE, _ENGINES, _RUN_ENGINES, ("engine-prepare",), concurrent=True),
    _stage(
        "engine-start",
        ENGINE,
        _ENGINES,
        _RUN_ENGINES,
        ("engine-check",),
        ("engine_identity",),
        concurrent=True,
    ),
    _stage(
        "engine-probe",
        ENGINE,
        _ENGINES,
        "Proving the live HTTP process",
        ("engine-start",),
        concurrent=True,
    ),
    _stage(
        "cache-capture",
        ENGINE,
        _ENGINES,
        "Capturing the live cache layout",
        ("engine-probe",),
        ("cache_geometry",),
        capability=CACHE_CAPTURE,
        concurrent=True,
    ),
    # An engine without a captured layout sizes its budget from measured handoffs. The engine
    # sends them to the next engine role with the same image, model configuration and cache
    # launch inputs. The handoffs load that other engine, so the measurements run one at a time.
    _stage(
        "transfer-measure",
        ENGINE,
        _FABRIC,
        "Measuring KV handoffs",
        ("engine-probe",),
        ("handoff_geometry",),
        capability=TRANSFER_MEASUREMENT,
    ),
    # Groups follow the captured layouts and measured handoffs, so a group whose engines differ
    # in geometry splits.
    _stage(
        "cache-groups",
        WORKSTATION,
        _ENGINES,
        "Deriving cache-equivalence groups",
        ("discover", "cache-capture", "transfer-measure"),
    ),
    # A group's budget is one short read and a calculation from the fabric plan that the
    # deployment caches, so the groups take turns. An edge's bandwidth sample shares links with
    # the other edges, so the edges are measured one at a time.
    _stage("fabric-budget", GROUP, _FABRIC, "Building the source budget", ("cache-groups",)),
    _stage(
        "fabric-edge",
        EDGE,
        _FABRIC,
        "Binding each sample to a directed route",
        ("fabric-budget",),
        ("link",),
    ),
    _stage(
        "fleet-inventory",
        ROUTER,
        _ATTEST,
        "Checking the router inventory",
        ("roles",),
        concurrent=True,
    ),
    # Attestation reads no fabric output. It follows fabric, which needs idle engines.
    _stage(
        "attest-capture",
        ENGINE,
        _ATTEST,
        "Capturing the attestation",
        ("fabric-edge", "fleet-inventory"),
        ("binding", "engine_contract"),
        concurrent=True,
    ),
    _stage(
        "sidecar-start",
        ENGINE,
        _ATTEST,
        "Starting the sidecar",
        ("attest-capture",),
        ("sidecar_identity",),
        concurrent=True,
    ),
    _stage(
        "sidecar-verify",
        ENGINE,
        _ATTEST,
        "Verifying the sidecar",
        ("sidecar-start",),
        concurrent=True,
    ),
    _stage(
        "finalize-fleet",
        ROUTER,
        _ATTEST,
        "Finalizing the fleet contract",
        ("sidecar-verify",),
        concurrent=True,
    ),
    # Profiling and calibration run once, from the primary router's host. They measure the
    # engines and do not prove them. A new run directory may therefore reuse an earlier run's
    # evidence while every fact that reruns them matches. fleet-limits copies the evidence into
    # the routers' fleet for this run.
    _stage(
        "profile",
        WORKSTATION,
        _PROFILE,
        "Profiling idle engines",
        ("finalize-fleet",),
        reusable=True,
    ),
    _stage(
        "calibrate",
        WORKSTATION,
        _PROFILE,
        "Calibrating the first-token deadline",
        ("profile",),
        reusable=True,
    ),
    _stage(
        "fleet-limits",
        WORKSTATION,
        _PROFILE,
        "Reusing or repeating the calibration",
        ("calibrate",),
    ),
    # Each router host's preflight measures prefill pace and sends KV handoffs between the
    # engines, so the router hosts run it one at a time.
    _stage("preflight", ROUTER, _PROFILE, "Running preflight", ("fleet-limits",)),
    _stage(
        "witness-start",
        WORKSTATION,
        _SERVE,
        "Starting the lease witness",
        ("roles",),
        ("witness_identity",),
        capability=ROUTER_PAIR,
    ),
    # The primary router starts before the standby, so the routers start one at a time.
    _stage(
        "router-start",
        ROUTER,
        _SERVE,
        "Starting the router pair",
        ("preflight", "witness-start"),
        ("router_identity",),
    ),
    _stage(
        "load-balancer",
        WORKSTATION,
        _SERVE,
        "Starting the load balancer",
        ("router-start",),
        ("load_balancer_identity",),
        capability=ROUTER_PAIR,
    ),
    _stage(
        "monitoring",
        WORKSTATION,
        _SERVE,
        "Starting the monitoring stack",
        ("load-balancer",),
        ("monitoring_identity",),
    ),
    # The trial runs only with `--trial`; it holds its own forwards to the hosts.
    _stage("trial", WORKSTATION, _SERVE, "Running the initial capacity trial", ("monitoring",)),
)


def _reruns(*names: str) -> tuple[Rerun, ...]:
    return tuple(Rerun(name) for name in names)


def _onward(name: str) -> Rerun:
    return Rerun(name, onward=True)


_SERVING = ("preflight", "router-start", "trial")
# A changed cache geometry, captured or measured, re-derives the groups and the fabric budget.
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
        # Discovery groups the roles into hosts by destination and records each host's
        # hardware, and the model stage stages the checkpoint on the hosts that record lists.
        (Rerun("access"), Rerun("images"), Rerun("model"), _onward("discover")),
    ),
    # Discovery's inventory, the role files, the routers' fleet files and every stage that starts
    # or checks a router, the load balancer or the witness follow these hosts. No engine stage does.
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
    # The tree a host holds can change when no stage runs, so every run reads its file status
    # again. The read opens no file.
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
        "Topology discover derived",
        "Each engine's host, GPU IDs, ports, fabric interface, transport, HCA port, GID index "
        "and RoCE mode, and the source of each derived value",
        (_onward("roles"),),
    ),
    Fact(
        "release",
        INPUT,
        WORKSTATION,
        "Release",
        "`spec.release.version` and `spec.release.manifestSha256`, whose SHA-256 each role "
        "environment records as `NARWHAL_DEPLOYMENT_REVISION`",
        (_onward("images"),),
    ),
    # A host can lose a pulled image when no stage runs, so every run reads each host's images
    # again. The pull gives back the same image, so only the pull runs again.
    Fact(
        "host_images",
        LIVE,
        HOST,
        "Release image removed from a host",
        "The image ID of each release image the host runs",
        _reruns("images"),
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
        "Profiling sweep or warmup",
        "The prefill and decode sweep lengths, the decode concurrency and the warmup requests",
        # fleet-limits copies the profile into the fleet the routers and preflight load.
        _reruns("profile", "fleet-limits", *_SERVING),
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
        "The Prometheus and Grafana listen addresses, the fleet name and the Alertmanager URL",
        _reruns("monitoring"),
    ),
    # The router role files hold these for a shell or a monitoring stack that someone starts by
    # hand on the host. The stages that read one take it from the run's inputs, and their own
    # facts rerun them.
    Fact(
        "role_settings",
        INPUT,
        WORKSTATION,
        "Router or monitoring setting that the router role files hold",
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
    # A launch directory starts one recorded engine. After that engine stops, the run prepares
    # and checks the engine again in a fresh directory. An interrupted start that the run never
    # recorded leaves the directory usable. `engine-start` takes the directory back.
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
        "The SHA-256 of `cache-layout.json` without `plan_sha256`, which names its launch "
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
