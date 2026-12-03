"""Tests for the Kubernetes API client, the informer and the work queue."""

from __future__ import annotations

import json
import shutil

import certifi
import httpx2
import pytest

from narwhal.runtime import kubernetes_api as k

SERVER = "https://api:6443"
LEASE_PATH = "/apis/coordination.k8s.io/v1/namespaces/ns/leases"


def lease(name="narwhal-router", version="1") -> dict:
    """Lease object in namespace ns."""
    return {
        "apiVersion": "coordination.k8s.io/v1",
        "kind": "Lease",
        "metadata": {"name": name, "namespace": "ns", "resourceVersion": version},
        "spec": {},
    }


def status(code: int, reason: str) -> httpx2.Response:
    """Status response of the API server for a code and reason."""
    body = {"kind": "Status", "code": code, "reason": reason, "message": f"{reason} here"}
    return httpx2.Response(code, json=body)


@pytest.fixture
def requests() -> list[httpx2.Request]:
    """Requests received by the fake API server."""
    return []


@pytest.fixture
def delays() -> list[float]:
    """Backoff delays that the client slept."""
    return []


@pytest.fixture
def answers() -> list:
    """Scripted answers of the fake API server."""
    return []


@pytest.fixture
def make_client(requests, delays, answers):
    """Make an API client that reads its answers from the script."""

    def make(token=None) -> k.ApiClient:
        def answer(request: httpx2.Request) -> httpx2.Response:
            requests.append(request)
            reply = answers.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        return k.ApiClient(
            k.Connection(SERVER, "ns", token=token),
            field_manager="narwhal-test",
            transport=httpx2.MockTransport(answer),
            sleep=delays.append,
            backoff=k.Backoff(base_s=0.5, cap_s=4.0, attempts=3, jitter=0.0),
        )

    return make


@pytest.fixture
def client(make_client) -> k.ApiClient:
    """API client without a token."""
    return make_client()


@pytest.mark.parametrize(
    ("options", "match"),
    [
        pytest.param({"base_s": float("inf")}, "finite", id="infinite-base"),
        pytest.param({"base_s": 0.0}, "base_s", id="zero-base"),
        pytest.param({"base_s": 2.0, "cap_s": 1.0}, "base_s", id="cap-below-base"),
        pytest.param({"attempts": 0}, "attempt", id="no-attempts"),
        pytest.param({"jitter": 1.5}, "jitter", id="jitter-above-one"),
    ],
)
def test_backoff_refuses_settings_out_of_range(options, match):
    with pytest.raises(ValueError, match=match):
        k.Backoff(**options)


@pytest.mark.parametrize(
    ("failures", "retry_after", "rng", "expected"),
    [
        pytest.param(0, None, 0.0, 0.5, id="first"),
        pytest.param(2, None, 0.0, 2.0, id="doubles"),
        pytest.param(10, None, 0.0, 4.0, id="capped"),
        pytest.param(2, None, 1.0, 1.0, id="full-jitter"),
        pytest.param(0, 3.0, 0.0, 3.0, id="retry-after"),
        pytest.param(0, 60.0, 0.0, 4.0, id="retry-after-capped"),
    ],
)
def test_backoff_delay_grows_to_its_cap(failures, retry_after, rng, expected):
    backoff = k.Backoff(base_s=0.5, cap_s=4.0, jitter=0.5)

    assert backoff.delay(failures, retry_after, rng=lambda: rng) == expected


def test_service_account_token_is_read_again_once_it_is_older_than_its_max_age(tmp_path, clock):
    path = tmp_path / "token"
    path.write_text("first\n")
    token = k.ServiceAccountToken(path, max_age_s=60.0, clock=clock)

    assert token.value() == "first"
    path.write_text("second")
    clock.advance(59.0)
    assert token.value() == "first"
    clock.advance(1.0)
    assert token.value() == "second"


def test_service_account_token_refresh_reports_a_rotation(tmp_path):
    path = tmp_path / "token"
    path.write_text("first")
    token = k.ServiceAccountToken(path)
    token.value()

    assert not token.refresh()
    path.write_text("second")
    assert token.refresh()


@pytest.mark.parametrize(
    "content", [b"", b"two words", b"x" * (64 * 1024 + 1)], ids=["empty", "space", "too-long"]
)
def test_service_account_token_refuses_a_file_without_a_usable_token(tmp_path, content):
    path = tmp_path / "token"
    path.write_bytes(content)

    with pytest.raises(k.InClusterConfigError, match="token"):
        k.ServiceAccountToken(path).value()


def test_service_account_token_reports_a_missing_file(tmp_path):
    with pytest.raises(k.InClusterConfigError, match="cannot read"):
        k.ServiceAccountToken(tmp_path / "token").value()


@pytest.fixture
def account(tmp_path):
    """Service account directory with a namespace, a token and a CA bundle."""
    (tmp_path / "namespace").write_text("narwhal\n")
    (tmp_path / "token").write_text("abc.def.ghi")
    shutil.copy(certifi.where(), tmp_path / "ca.crt")
    return tmp_path


def test_in_cluster_builds_the_connection_from_the_pod_service_account(account):
    environ = {"KUBERNETES_SERVICE_HOST": "fd00::1", "KUBERNETES_SERVICE_PORT": "443"}

    connection = k.in_cluster(account, environ)

    assert (connection.server, connection.namespace) == ("https://[fd00::1]:443", "narwhal")
    assert connection.token.value() == "abc.def.ghi"


@pytest.mark.parametrize(
    ("damage", "environ", "match"),
    [
        pytest.param(None, {"KUBERNETES_SERVICE_HOST": "h"}, "KUBERNETES_SERVICE", id="no-port"),
        pytest.param("namespace", None, "namespace", id="no-namespace"),
        pytest.param("ca.crt", None, "CA", id="no-ca"),
        pytest.param("token", None, "token", id="no-token"),
    ],
)
def test_in_cluster_refuses_an_incomplete_service_account(account, damage, environ, match):
    if damage:
        (account / damage).unlink()
    environ = environ or {"KUBERNETES_SERVICE_HOST": "10.0.0.1", "KUBERNETES_SERVICE_PORT": "443"}

    with pytest.raises(k.InClusterConfigError, match=match):
        k.in_cluster(account, environ)


def test_kind_paths_follow_the_api_group_and_scope():
    assert k.LEASE.path("ns") == LEASE_PATH
    assert k.CONFIG_MAP.path("ns") == "/api/v1/namespaces/ns/configmaps"
    assert k.NODE.path(None) == "/api/v1/nodes"
    with pytest.raises(ValueError, match="namespaced"):
        k.POD.path(None)


def test_key_names_namespaced_and_cluster_objects_as_client_go_does():
    assert k.key({"metadata": {"name": "a", "namespace": "ns"}}) == "ns/a"
    assert k.key({"metadata": {"name": "node-1"}}) == "node-1"


@pytest.mark.parametrize(
    ("options", "match"),
    [
        pytest.param({"field_manager": ""}, "field manager", id="no-field-manager"),
        pytest.param({"namespace": "Bad"}, "namespace", id="bad-namespace"),
        pytest.param({"server": "http://api:80", "token": True}, "https", id="token-over-http"),
    ],
)
def test_api_client_refuses_an_unsafe_connection(tmp_path, options, match):
    token = k.ServiceAccountToken(tmp_path / "token") if options.get("token") else None
    connection = k.Connection(
        options.get("server", SERVER), options.get("namespace", "ns"), None, token
    )

    with pytest.raises(ValueError, match=match):
        k.ApiClient(connection, field_manager=options.get("field_manager", "m"))


def test_get_returns_the_object_and_none_for_a_missing_one(client, answers, requests):
    answers.extend([httpx2.Response(200, json=lease()), status(404, "NotFound")])

    assert client.get(k.LEASE, "narwhal-router") == lease()
    assert client.get(k.LEASE, "absent") is None
    assert requests[0].url.path == f"{LEASE_PATH}/narwhal-router"


def test_get_refuses_a_name_that_would_change_the_request_path(client):
    with pytest.raises(ValueError, match="DNS subdomain"):
        client.get(k.LEASE, "../secrets")


@pytest.fixture
def token_file(tmp_path):
    """Token file that holds the token old."""
    path = tmp_path / "token"
    path.write_text("old")
    return path


@pytest.fixture
def token_client(make_client, token_file) -> k.ApiClient:
    """API client that sends the token of the token file."""
    return make_client(k.ServiceAccountToken(token_file))


def test_requests_carry_the_service_account_token_and_retry_once_after_a_rotation(
    token_client, token_file, answers, requests
):
    answers.append(httpx2.Response(200, json=lease()))
    token_client.get(k.LEASE, "narwhal-router")
    answers.extend([status(401, "Unauthorized"), httpx2.Response(200, json=lease())])
    token_file.write_text("new")

    assert token_client.get(k.LEASE, "narwhal-router") == lease()
    assert len(requests) == 3
    assert requests[-1].headers["authorization"] == "Bearer new"


def test_a_read_retries_a_server_error_after_the_backoff(client, answers, delays):
    answers.extend(
        [
            status(503, "Unavailable"),
            httpx2.ConnectError("refused"),
            httpx2.Response(200, json=lease()),
        ]
    )

    assert client.get(k.LEASE, "narwhal-router") == lease()
    assert delays == [0.5, 1.0]


def test_a_read_raises_unavailable_once_every_attempt_failed(client, answers):
    answers.extend([status(503, "Unavailable")] * 3)

    with pytest.raises(k.Unavailable, match="503"):
        client.get(k.LEASE, "narwhal-router")


@pytest.mark.parametrize(
    "reply",
    [status(503, "Unavailable"), httpx2.ReadTimeout("no reply")],
    ids=["server-error", "lost-reply"],
)
def test_a_write_that_may_have_landed_raises_outcome_unknown_without_a_retry(
    client, answers, requests, reply
):
    answers.extend([reply])

    with pytest.raises(k.OutcomeUnknown, match="read it again"):
        client.replace(k.LEASE, lease())

    assert len(requests) == 1


def test_a_write_retries_a_429_after_its_retry_after(client, answers, delays):
    throttled = httpx2.Response(429, headers={"retry-after": "2"}, json={})
    answers.extend([throttled, httpx2.Response(201, json=lease())])

    assert client.create(k.LEASE, lease()) == lease()
    assert delays == [2.0]


@pytest.mark.parametrize(
    ("code", "reason", "error"),
    [
        (409, "AlreadyExists", k.Conflict),
        (410, "Expired", k.Gone),
        (403, "Forbidden", k.KubernetesError),
    ],
    ids=["conflict", "gone", "forbidden"],
)
def test_an_api_status_raises_the_matching_error(client, answers, code, reason, error):
    answers.extend([status(code, reason)])

    with pytest.raises(error, match=reason) as raised:
        client.create(k.LEASE, lease())

    assert raised.value.code == code


@pytest.mark.parametrize(
    ("obj", "match"),
    [
        pytest.param({**lease(), "kind": "Pod"}, "not a coordination", id="other-kind"),
        pytest.param({"metadata": {}}, "metadata.name", id="no-name"),
        pytest.param({"metadata": {"name": "a", "namespace": "Bad_ns"}}, "DNS label", id="ns"),
    ],
)
def test_a_write_refuses_an_object_that_is_not_the_kind_it_names(client, obj, match):
    with pytest.raises(ValueError, match=match):
        client.create(k.LEASE, obj)


def test_replace_needs_the_resource_version_it_read(client):
    stale = lease()
    del stale["metadata"]["resourceVersion"]

    with pytest.raises(ValueError, match="resourceVersion"):
        client.replace(k.LEASE, stale)


def test_list_reads_every_page_and_starts_again_after_an_expired_continue_token(
    client, answers, requests
):
    def page(names, version, more=None):
        items = [{"metadata": {"name": name, "resourceVersion": "1"}} for name in names]
        meta = {"resourceVersion": version, **({"continue": more} if more else {})}
        return httpx2.Response(200, json={"kind": "LeaseList", "metadata": meta, "items": items})

    answers.extend(
        [
            page(["a"], "5", more="c1"),
            status(410, "Expired"),
            page(["a"], "7", more="c2"),
            page(["b"], "7"),
        ]
    )

    listing = client.list(k.LEASE, labels={"app": "narwhal"})

    assert [item["metadata"]["name"] for item in listing.items] == ["a", "b"]
    assert listing.items[0]["kind"] == "Lease"
    assert listing.resource_version == "7"
    assert requests[0].url.params["labelSelector"] == "app=narwhal"


def test_list_refuses_a_selector_that_is_no_plain_equality(client):
    with pytest.raises(ValueError, match="selector"):
        client.list(k.POD, labels={"app": "a,b"})


def test_watch_yields_each_event_from_the_resource_version(client, answers, requests):
    lines = [
        {"type": "ADDED", "object": lease(version="2")},
        {"type": "BOOKMARK", "object": {"metadata": {"resourceVersion": "3"}}},
    ]
    body = "\n".join(json.dumps(line) for line in lines) + "\n\n"
    answers.extend([httpx2.Response(200, text=body)])

    events = list(client.watch(k.LEASE, resource_version="1", timeout_s=60))

    assert [event.type for event in events] == ["ADDED", "BOOKMARK"]
    assert requests[0].url.params["resourceVersion"] == "1"
    assert requests[0].url.params["timeoutSeconds"] == "60"


@pytest.mark.parametrize(
    ("line", "error", "match"),
    [
        pytest.param(
            {"type": "ERROR", "object": {"code": 410, "reason": "Expired"}},
            k.Gone,
            "Expired",
            id="gone",
        ),
        pytest.param({"type": "ADDED"}, k.KubernetesError, "without an object", id="no-object"),
        pytest.param(
            {"type": "OTHER", "object": {}}, k.KubernetesError, "OTHER", id="unknown-type"
        ),
        pytest.param("not json", k.KubernetesError, "not JSON", id="not-json"),
    ],
)
def test_watch_raises_on_an_error_or_malformed_event(client, answers, line, error, match):
    text = line if isinstance(line, str) else json.dumps(line)
    answers.extend([httpx2.Response(200, text=text + "\n")])

    with pytest.raises(error, match=match):
        list(client.watch(k.LEASE, resource_version="1"))


def test_watch_needs_a_resource_version(client):
    with pytest.raises(ValueError, match="resourceVersion"):
        next(client.watch(k.LEASE, resource_version=""))


def test_delete_with_a_uid_sends_the_precondition_and_reports_a_missing_object(
    client, answers, requests
):
    answers.extend([httpx2.Response(200, json={}), status(404, "NotFound")])

    assert client.delete(k.JOB, "warmup", uid="u-1")
    assert not client.delete(k.JOB, "warmup", uid="u-1")
    sent = json.loads(requests[0].content)
    assert (sent["preconditions"], sent["propagationPolicy"]) == ({"uid": "u-1"}, "Background")


@pytest.mark.parametrize(
    ("kind", "propagation", "match"),
    [(k.POD, "Later", "propagation"), (k.JOB, "Orphan", "background")],
    ids=["unknown", "job-orphan"],
)
def test_delete_refuses_a_propagation_that_leaves_pods_behind(client, kind, propagation, match):
    with pytest.raises(ValueError, match=match):
        client.delete(kind, "x", propagation=propagation)


def test_log_returns_the_whole_container_log(client, answers, requests):
    answers.extend([httpx2.Response(200, content=b"line 1\nline 2\n")])

    assert client.log("engine-0", container="vllm", limit_bytes=100) == b"line 1\nline 2\n"
    assert requests[0].url.params["limitBytes"] == "101"


def test_log_raises_past_the_byte_bound(client, answers):
    answers.extend([httpx2.Response(200, content=b"x" * 11)])

    with pytest.raises(k.LogTooLarge, match="10 bytes"):
        client.log("engine-0", limit_bytes=10)


@pytest.mark.parametrize(
    ("body", "patch_type"), [({"a": 1}, "json"), ([{"op": "add"}], "merge")], ids=["json", "merge"]
)
def test_patch_refuses_a_body_of_the_other_patch_type(client, body, patch_type):
    with pytest.raises(ValueError, match="patch"):
        client.patch(k.LEASE, "x", body, patch_type=patch_type)


def test_apply_sends_a_server_side_apply_as_the_field_manager(client, answers, requests):
    answers.extend([httpx2.Response(200, json=lease())])

    client.apply(k.LEASE, lease(), force=True)

    assert requests[0].method == "PATCH"
    assert requests[0].headers["content-type"] == "application/apply-patch+yaml"
    assert requests[0].url.params["fieldManager"] == "narwhal-test"
    assert requests[0].url.params["force"] == "true"


class Source:
    """Fake informer source that serves scripted listings and watches."""

    def __init__(self, listings, watches) -> None:
        self.listings = list(listings)
        self.watches = list(watches)

    def list(self, kind, *, namespace=None, labels=None):
        """Next scripted listing."""
        return self.listings.pop(0)

    def watch(self, kind, *, resource_version, namespace=None, labels=None, timeout_s=0.0):
        """Events of the next scripted watch, raised when it is an exception."""
        events = self.watches.pop(0)
        if isinstance(events, Exception):
            raise events
        yield from events


def obj(name, version) -> dict:
    """Object in namespace ns at a resource version."""
    return {"metadata": {"name": name, "namespace": "ns", "resourceVersion": version}}


def test_informer_lists_then_follows_the_watch_into_its_cache(clock):
    seen = []
    source = Source(
        [k.Listing([obj("a", "1"), obj("b", "1")], "1")],
        [[k.WatchEvent("MODIFIED", obj("a", "2")), k.WatchEvent("DELETED", obj("b", "3"))]],
    )
    informer = k.Informer(source, k.LEASE, handler=lambda e: seen.append((e.type, k.key(e.object))))

    informer.pump()

    assert seen == [("ADDED", "ns/a"), ("ADDED", "ns/b"), ("MODIFIED", "ns/a"), ("DELETED", "ns/b")]
    assert informer.synced
    assert informer.resource_version == "3"
    assert informer.items() == [obj("a", "2")]
    assert informer.get("ns/b") is None


def test_informer_lists_again_after_a_gone_watch_and_reports_the_difference():
    seen = []
    source = Source(
        [
            k.Listing([obj("a", "1"), obj("b", "1")], "1"),
            k.Listing([obj("a", "4"), obj("c", "4")], "4"),
        ],
        [k.Gone(410, "Expired", "too old"), []],
    )
    informer = k.Informer(source, k.LEASE, handler=lambda e: seen.append((e.type, k.key(e.object))))

    informer.pump()

    assert seen[2:] == [("MODIFIED", "ns/a"), ("ADDED", "ns/c"), ("DELETED", "ns/b")]
    assert informer.resource_version == "4"


def test_informer_resync_replays_the_cache_once_the_interval_passed(clock):
    seen = []
    source = Source([k.Listing([obj("a", "1")], "1")], [[]])
    informer = k.Informer(
        source, k.LEASE, handler=lambda e: seen.append(e.type), resync_s=30.0, clock=clock
    )
    informer.pump()

    assert not informer.resync()
    clock.advance(30.0)
    assert informer.resync()
    assert seen == ["ADDED", "SYNC"]


def test_informer_refuses_a_resync_interval_that_is_not_positive():
    with pytest.raises(ValueError, match="resync"):
        k.Informer(Source([], []), k.LEASE, resync_s=0.0)


def test_workqueue_holds_a_key_once_and_requeues_one_added_while_processing():
    queue = k.WorkQueue()
    queue.add("a")
    queue.add("a")
    queue.add("b")

    assert len(queue) == 2
    assert queue.get(0) == "a"
    queue.add("a")
    assert queue.get(0) == "b"
    assert queue.get(0) is None
    queue.done("a")
    assert queue.get(0) == "a"


def test_workqueue_delays_a_key_until_it_is_due(clock):
    queue = k.WorkQueue(clock=clock)
    queue.add_after("a", 5.0)
    queue.add_after("a", 10.0)

    assert queue.get(0) is None
    clock.advance(5.0)
    assert queue.get(0) == "a"


def test_workqueue_rate_limits_a_failing_key_until_it_is_forgotten(clock):
    queue = k.WorkQueue(clock=clock, backoff=k.Backoff(base_s=1.0, cap_s=8.0, jitter=0.0))
    queue.add_rate_limited("a")
    queue.add_rate_limited("a")

    assert queue.failures("a") == 2
    clock.advance(1.0)
    assert queue.get(0) == "a"
    queue.forget("a")
    assert queue.failures("a") == 0


def test_workqueue_returns_none_after_shutdown():
    queue = k.WorkQueue()
    queue.add("a")
    queue.shutdown()
    queue.add("b")

    assert queue.get() is None
