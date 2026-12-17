"""Hand-written parts of the HTTP API reference pages."""

from __future__ import annotations

import re
from dataclasses import dataclass

from narwhal.engines.residency import MAX_RETAINED_CHANGE_BLOCKS, MAX_RETAINED_CHANGES
from narwhal.serving.ingress import OPEN_READS

NUMBER = re.compile(r"`?-?\d+(\.\d+)?`?")


@dataclass(frozen=True)
class Route:
    """Hand-written parts of one route.

    `text` follows the heading of the route and `after` follows its generated tables. `group`
    labels the route in the route table of the page. `before` pairs a heading with the Markdown
    of a section that precedes the route. `summary` is the summary of a route that the OpenAPI
    document of the application does not list.
    """

    method: str
    path: str
    text: str
    after: str = ""
    group: str = ""
    before: tuple[tuple[str, str], ...] = ()
    summary: str = ""


@dataclass(frozen=True)
class Page:
    """Hand-written parts of one HTTP reference page and the routes on it.

    `application` names the FastAPI application of the routes, `router` or `sidecar`. `lead`
    pairs a heading with the Markdown of a section before the routes, and `sections` with one
    after them.
    """

    path: str
    title: str
    description: str
    intro: str
    application: str
    routes: tuple[Route, ...]
    lead: tuple[tuple[str, str], ...] = ()
    sections: tuple[tuple[str, str], ...] = ()


def table(header: tuple[str, ...], *rows: tuple[str, ...]) -> str:
    """Markdown table, centered in each column that holds only numbers."""

    def separator(index: int) -> str:
        column = [row[index] for row in rows if row[index]]
        numbers = column and all(NUMBER.fullmatch(cell) for cell in column)
        return " :---: |" if numbers else " --- |"

    lines = ["| " + " | ".join(header) + " |", "|" + "".join(map(separator, range(len(header))))]
    lines += ["|" + "".join(f" {cell} |" if cell else " |" for cell in row) for row in rows]
    return "\n".join(lines)


# Replaced by the generated table of the fields that each engine backend reserves.
RESERVED_FIELDS = "<reserved fields>"

STATUS = ("Outcome", "Status")
CONTROL_STATUS = ("Outcome", "Status", "Error type")
NOT_CONTROLLING = (
    "The router does not control the fleet, or it is stopping",
    "503",
    "`standby`",
)
UNAUTHENTICATED = ("No control token", "401", "`unauthenticated`")
AUTHENTICATION = "[Authentication](control.md#authentication)"
LIFECYCLE_DOCUMENT = "[lifecycle document](../files/router-state.md#lifecycle-document)"
MEMBERSHIP_ERRORS = "Every response carries the membership document. A refusal sets `error`."
BUILDS_DOCUMENT = "[engine builds document](../files/router-state.md#engine-builds-document)"
BUILD_ERRORS = f"Every response carries the {BUILDS_DOCUMENT}, with `error` set on a refusal."
BODY_REFUSALS = (
    "HTTP 401 carries the `unauthenticated` error object. The router answers a body that does not "
    'match the request fields with HTTP 422 and a `{"detail": [...]}` body.'
)

COMPLETIONS = Page(
    path="reference/http-api/completions.md",
    title="Completion routes",
    description=(
        "The two completion routes of the router: body checks, streaming, reserved fields, "
        "status codes and error types."
    ),
    intro=(
        "The router serves the OpenAI completion routes `POST /v1/completions` and `POST "
        "/v1/chat/completions`. Most requests run a prefill leg on a prefill engine and decode "
        "on a decode engine. On TensorRT-LLM, requests with an output limit of 1 run as one call "
        "on the prefill engine. See [Sequential connectors]"
        "(../../concepts/kv-handoff.md#sequential-connectors). The two routes share the body "
        "checks, the streaming behavior, "
        "and the [errors](#errors) below. They differ in the prompt field and in the response "
        "without `stream`. For the admission checks behind the 429 and 503 responses, see "
        "[Admission and retries](../../concepts/admission.md)."
    ),
    application="router",
    routes=(
        Route(
            "POST",
            "/v1/completions",
            "Serves a text completion request. The prompt is the `prompt` field. Without "
            "`stream`, the response has `object` set to `text_completion`, and its choice "
            "carries the output in `text`.",
        ),
        Route(
            "POST",
            "/v1/chat/completions",
            "Serves a chat completion request. The prompt is the `messages` array. Without "
            "`stream`, the response has `object` set to `chat.completion`, and its choice "
            "carries a `message` of role `assistant` with the output in `content` and any "
            "tool calls in `tool_calls`. For some backends, the router refuses more body fields on "
            "this route. See [Backend fields](#backend-fields).",
        ),
    ),
    sections=(
        (
            "Request body",
            "The router checks these rules before it places a request, and returns HTTP 400 with "
            "`invalid_request_error` for the first rule that fails.\n\n"
            + "\n".join(
                f"- {rule}"
                for rule in (
                    "The body is a JSON object.",
                    "Each number is finite, all text is valid Unicode, and values are nested at "
                    "most 500 levels deep.",
                    "`model` is a string, `stream` is a boolean, and `n`, `best_of`, "
                    "`max_tokens` and `max_completion_tokens` are 64-bit integers.",
                    "`prompt` contains one prompt: a string, an array of token IDs, or a "
                    "single-element array wrapping one of those.",
                    "`prompt_embeds` contains one prompt; when set, `prompt` must be absent or "
                    "empty.",
                    "`messages` is an array of objects.",
                    "Every media part in `messages` uses a media type tested on the backend, "
                    "every content part's `type` is a supported text type or tested media part "
                    "type, and no content part sets `uuid`. See "
                    "[Media types](../backends.md#media-types).",
                    "Each image in a `data:` URL in `messages` has at most 178,956,970 pixels, "
                    "the maximum that Pillow decodes on the engines.",
                    "Each `image_url` and `audio_url` in `messages` is a `data:` URL, or an HTTP "
                    "or HTTPS URL whose host is in `serving.media_domains`. Each `video_url` is "
                    "an HTTP or HTTPS URL on such a host.",
                    "Inline audio, in an `audio_url` `data:` URL or an `input_audio` part, is "
                    "WAV, FLAC, Ogg, or MP3 in base64. See "
                    "[Media URLs](../../concepts/security.md#media-urls).",
                    "`media_io_kwargs` and `mm_processor_kwargs` are absent.",
                    "`n` and `best_of` are at most 1: the prefill leg runs with "
                    "`max_tokens=1`, and the two legs would sample differently.",
                    "Without `stream`, `audio` is absent, `modalities` is absent or "
                    '`["text"]`, and `tools` is an array of objects of type `function`.',
                    "The body sets no field that the backend reserves.",
                    "The backend supports the request. See "
                    "[Request limits](../backends.md#request-limits).",
                )
            )
            + "\n\nThe router returns HTTP 413 if the request body exceeds "
            "`serving.max_request_bytes`, and HTTP 404 (`model_not_found`) if `model` does not "
            "match the served model.\n\n"
            "Media in a `data:` URL counts toward `serving.max_request_bytes` in base64, which "
            "takes 4 bytes for every 3 bytes of the file. With the default limit of 4 MiB "
            "(4,194,304 bytes), a request carries at most 3 MiB (3,145,728 bytes) of inline "
            "media, minus three-quarters of the remaining body size. To accept larger media, "
            "raise `serving.max_request_bytes`.",
        ),
        (
            "Backend fields",
            "The router sets the reserved fields in engine requests. If a request body sets one, "
            "the router returns HTTP 400 with `<field> is reserved for Narwhal`. "
            "A dotted name is a key of an object field. On `/v1/chat/completions`, the router "
            "also returns HTTP 400 when a request body sets any field in the Refused on "
            "`/v1/chat/completions` column.\n\n" + RESERVED_FIELDS,
        ),
        (
            "Responses",
            "With `stream: true`, the router relays the server-sent events of the decode engine "
            "as `text/event-stream`. When a request fails after the stream has started, the HTTP "
            "status is already 200, so clients must check the stream for an error. The stream "
            "ends with one `data:` event whose `error` object has a `message`, the leg that "
            "failed (`prefill` or `decode`) as `type`, and one of these values as `code`:\n\n"
            "- `expired`: The request deadline, `serving.request_timeout_s`, passed.\n"
            "- `failed`: The request failed for another reason, such as an engine failure.\n\n"
            "Without `stream`, the router reads the decode stream and returns one JSON object "
            "with one choice, in the form of the route. A decode stream with more than one output "
            "sequence fails the request with HTTP 502. When the decode stream omits `usage`, "
            "the router adds a `usage` object using the output tokens it counted and the prompt "
            "tokens the decode engine reported. If the engine did not report a prompt token "
            "count, the router uses its own prompt count or estimate. It omits `usage` when a "
            "media prompt's length comes only from an estimate, because pixel-based estimates "
            "are approximate."
            "\n\nEvery response carries `x-request-id`, "
            "the request ID the router assigns, except the HTTP 500 of an unhandled error. The "
            "router forwards an `x-request-id` header of the client to the engines and records it "
            "in the journal as `client_rid`.",
        ),
        (
            "Errors",
            'Error responses use `{"error": {"message": ..., "type": ...}}`. Depending on the '
            "error, `error` may also include:\n\n"
            "- `param`: The invalid request field, or null for whole-body errors such as "
            "malformed JSON. Omitted when `n` or `best_of` exceeds 1.\n"
            "- `code`: `model_not_found` for an unknown model, null on responses that include "
            "`param`, or the same value as `type` on HTTP 502, 503, and 504 responses (except "
            "`request_expired` and `queue_expired`, which omit `code`).\n"
            "- `reason`: Why the router is not ready on HTTP 503 responses. Omitted if the "
            "router was ready when it accepted the request, then had no available engine for "
            "placement.\n\n"
            "When an engine rejects an invalid request, `message` includes up to 500 characters "
            "of the engine error, with engine addresses replaced by `<engine>`.\n\n"
            "The `Retry-After` header specifies how many seconds to wait before retrying. For "
            "a [predictive admission](../../concepts/admission.md#predictive-admission) `queue` "
            "refusal, the router estimates this delay from the queued work ahead of the request. "
            "For all other retryable error responses, the router sets `Retry-After: 1`.\n\n"
            + table(
                ("Outcome", "Status", "Error type", "Retry-After"),
                ("A body check failed", "400", "`invalid_request_error`", ""),
                ("`model` is another model", "404", "`invalid_request_error`", ""),
                ("Body larger than `serving.max_request_bytes`", "413", "`request_too_large`", ""),
                (
                    "Router in-flight limit and `serving.queue_capacity` are full",
                    "429",
                    "`server_overloaded_error`",
                    "yes",
                ),
                (
                    "Event-loop lag or request sizing delay reached the saturation threshold",
                    "429",
                    "`server_overloaded_error`",
                    "yes",
                ),
                (
                    "In predictive admission, no engine in the fleet can prefill the prompt "
                    "within the TTFT budget",
                    "400",
                    "`invalid_request_error`",
                    "",
                ),
                (
                    "Any other predictive admission refusal",
                    "429",
                    "`server_overloaded_error`",
                    "yes",
                ),
                (
                    "The router does not hold the lease",
                    "503",
                    "`standby`",
                    "yes",
                ),
                ("The router is not ready", "503", "`not_ready`", "yes"),
                (
                    "The router controls the fleet and no engine is available",
                    "503",
                    "`backend_unavailable`",
                    "yes",
                ),
                (
                    "No engine can be placed: before the first attempt, or after one",
                    "503",
                    "`no_schedulable_engines` or `backend_unavailable`",
                    "yes",
                ),
                (
                    "The router ran out of file descriptors or memory while it opened a "
                    "connection to an engine",
                    "503",
                    "`admission`, `prefill` or `decode`",
                    "yes",
                ),
                (
                    "`serving.request_timeout_s` expired before any output",
                    "504",
                    "`request_expired`",
                    "",
                ),
                (
                    "The admission queue wait reached `serving.queue_timeout_s`",
                    "504",
                    "`queue_expired`",
                    "",
                ),
                ("A queue wait expired during placement", "504", "`expired`", ""),
                (
                    "The KV handoff bound passed before decode dispatch",
                    "504",
                    "`handoff_expired`",
                    "",
                ),
                (
                    "An engine rejected an invalid request with HTTP 400, 413, or 422",
                    "400, 413, or 422",
                    "`invalid_request_error`, or `request_too_large` for 413",
                    "",
                ),
                (
                    "An engine timed out, or returned HTTP 408 or 504",
                    "504",
                    "`admission`, `prefill` or `decode`",
                    "",
                ),
                (
                    "Any other engine failure, including HTTP 401 and 403, or an invalid engine "
                    "response",
                    "502",
                    "`admission`, `prefill` or `decode`",
                    "",
                ),
            ),
        ),
    ),
)

INSPECTION = Page(
    path="reference/http-api/inspection.md",
    title="Inspection routes",
    description="The model, health, readiness and metrics routes of the router.",
    intro=(
        "The router exposes four inspection routes: `/health`, `/ready`, `/v1/models` and "
        "`/metrics`. `/metrics` requires the control token, and the other three require none: see "
        f"{AUTHENTICATION}. For how to read them during operation, see "
        "[Checking fleet state](../../operate/state.md)."
    ),
    application="router",
    lead=(
        (
            "Health and readiness",
            "`/health` reports the state of a router and its engine counts. `/ready` reports "
            "whether the router accepts inference traffic:\n\n"
            + table(
                ("Route", "Question", "HTTP 200", "HTTP 503"),
                (
                    "`GET /health`",
                    "What state is this router in, and how many engines can it place on?",
                    "Every router that has not lost its lease, with the state in `status`. A "
                    "standby and a router in maintenance return HTTP 200 too.",
                    "The router lost its lease and is about to exit.",
                ),
                (
                    "`GET /ready`",
                    "Does this router accept completion requests?",
                    "The router accepts traffic.",
                    "Every other router, with the cause in `reason`.",
                ),
            ),
        ),
    ),
    routes=(
        Route(
            "GET",
            "/health",
            "Returns HTTP 200, or HTTP 503 from a router that lost its lease and is about to exit.",
        ),
        Route(
            "GET",
            "/ready",
            "Returns HTTP 200 while the router accepts traffic, and HTTP 503 with `Retry-After: "
            "1` otherwise. The HAProxy configuration that Narwhal deploys does not use the HTTP "
            "status. It reads the body and keeps a router in rotation while `controls_fleet` is "
            "`true` and `reason` is not `engine identity validation pending`. A router that "
            "controls the fleet therefore stays in rotation when `/ready` returns HTTP 503 for "
            "another reason, such as `no available engines`, and returns HTTP 503 to completion "
            "requests itself.",
            table(
                ("Field", "Type", "Description"),
                (
                    "`status`",
                    "`ready` or `not_ready`",
                    "`ready` when the router accepts traffic, else `not_ready`.",
                ),
                (
                    "`control_ready`",
                    "boolean",
                    "Whether the router controls the fleet, its monitoring loop is healthy and "
                    "it is not shutting down.",
                ),
                (
                    "`controls_fleet`",
                    "boolean",
                    "Whether the router controls the fleet and is not shutting down, regardless "
                    "of monitoring health or engine availability.",
                ),
                ("`epoch`", "integer", "Lease epoch known to the router."),
                ("`holder`", "string", "Holder name of that lease."),
                (
                    "`reason`",
                    "string",
                    "Reason the router is not accepting traffic. Empty when the router is ready.",
                ),
            )
            + "\n\n`reason` is the first of these that applies: a lease or takeover problem "
            "such as `lease renewal failed`, `shutting down`, a whole-wave drain, recovery or "
            "restart, `monitoring degraded: <stage> <class>`, `shadowing`, `lease expired`, "
            "`engine identity validation pending` and `no available engines`.",
        ),
        Route(
            "GET",
            "/v1/models",
            "Returns the one model that the router serves, `model` of the fleet file, with "
            "`owned_by` set to `narwhal`. The response is always HTTP 200.",
        ),
        Route(
            "GET",
            "/metrics",
            "Returns the router metrics in Prometheus text format 0.0.4, or in OpenMetrics 1.0.0 "
            "when the `Accept` header lists `application/openmetrics-text`. Both formats "
            "carry the same series. Sample values are floats, and the labels of a series are in "
            "name order. The route also accepts `HEAD`, and the OpenAPI schema does not list it. "
            f"It requires the control token and returns HTTP 401 without it: see {AUTHENTICATION}. "
            "For the metrics, see "
            "[Traffic metrics](../telemetry/traffic-metrics.md), [Role control "
            "metrics](../telemetry/control-metrics.md), [Engine and runtime "
            "metrics](../telemetry/engine-metrics.md) and [Deployment and process "
            "metrics](../telemetry/process-metrics.md).",
            "The deployment status metrics appear when `narwhal-serve` runs with "
            "`--deployment-status`, and the restart count when `NARWHAL_SUPERVISOR_CONTAINER` is "
            "set to the router's container.",
            summary="Prometheus counters and latency histograms",
        ),
    ),
)

STATE = Page(
    path="reference/http-api/state.md",
    title="State route",
    description="Every field of the narwhal.state document that GET /narwhal/state returns.",
    intro=(
        "`GET /narwhal/state` returns the current state of the router and its scheduler as the "
        "`narwhal.state` document. For how to read the state "
        "during operation, see [Checking fleet state](../../operate/state.md)."
    ),
    application="router",
    lead=(
        (
            "Common lookups",
            table(
                ("Question", "Fields"),
                (
                    "Does this router hold the lease, and at which epoch?",
                    "[`ha`](#ha): `role`, `epoch` and `holder`. `blocked` has the lease or "
                    "takeover problem of the router, and is empty without one.",
                ),
                (
                    "Is an engine eligible for placement?",
                    "`accepts_new` of the engine in [`lifecycle.engines.*`](#lifecycleengines).",
                ),
                (
                    "Why is an engine out of placement?",
                    "`ejected`, `quarantined` and `draining` list the engines. [`holds`](#holds) "
                    "and [`breaker`](#breaker) have the detail of a quarantine, a waiting role "
                    "change or an ejection, and `state` in "
                    "[`lifecycle.engines.*`](#lifecycleengines) that of a drain.",
                ),
                (
                    "Which role does each engine have?",
                    "[`pools`](#pools): the engines of the prefill pool and of the decode pool.",
                ),
                (
                    "What did the role controller decide last?",
                    "[`control.last_decision`](#controllast_decision): the proposed split in "
                    "`prefill` and `decode`, with `by`, `reason`, `result` and `applied`.",
                ),
            ),
        ),
    ),
    routes=(
        Route(
            "GET",
            "/narwhal/state",
            f"Returns the state document of the router. The route requires the control token: see "
            f"{AUTHENTICATION}.",
            table(
                CONTROL_STATUS,
                ("The router controls the fleet, or the request is diagnostic", "200", ""),
                UNAUTHENTICATED,
                NOT_CONTROLLING,
                ("`X-Narwhal-Diagnostic` is not a boolean", "422", ""),
            ),
        ),
    ),
)

CONTROL = Page(
    path="reference/http-api/control.md",
    title="Control routes",
    description=(
        "The lifecycle, membership, engine build, scrape target and handoff routes of the "
        "router, with their authentication, request fields, response fields and status codes."
    ),
    intro=(
        "The control routes drain and readmit engines, add and remove engines, accept the "
        "next engine build, and publish the scrape targets and the state handoff of the "
        "router. For the tasks, see [Draining and readmitting "
        "engines](../../operate/drain.md) and [Adding and removing "
        "engines](../../operate/membership.md).\n\nEvery route on this page requires the control "
        "token: see [Authentication](#authentication). The `GET` routes return HTTP 503 with an "
        "`error` object of type and code `standby`, a `reason` and `Retry-After: 1` when the "
        "router does not control the fleet or is stopping."
    ),
    application="router",
    lead=(
        (
            "Authentication",
            "A request to the router needs the router control token, the value of "
            "`NARWHAL_ROUTER_TOKEN` on the router, as `Authorization: Bearer <token>`. Without it "
            "the router returns HTTP 401 with `WWW-Authenticate: Bearer` and an `error` object of "
            "type `unauthenticated` and code `router_token_required`. A request with a method "
            "other than `GET`, `HEAD` and `OPTIONS` has a maximum body size of 64 KiB. A larger "
            "body returns HTTP 413. For the token, see [Security "
            "model](../../concepts/security.md).\n\n"
            "`POST /v1/completions` and `POST /v1/chat/completions` require no token: clients "
            "of the serving endpoint send them. These routes require no token for `GET`, `HEAD` "
            "and `OPTIONS` requests:\n\n"
            + table(
                ("Route", "Reason it needs no token"),
                *((f"`GET {path}`", reason) for path, reason in OPEN_READS.items()),
            )
            + "\n\nThis request drains the engine `e0`:\n\n"
            "```bash\n"
            "curl -s -X POST http://<router>/narwhal/lifecycle/drain \\\n"
            '  -H "Authorization: Bearer $NARWHAL_ROUTER_TOKEN" \\\n'
            '  -H "Content-Type: application/json" \\\n'
            """  -d '{"engines": ["e0"]}'\n"""
            "```",
        ),
    ),
    routes=(
        Route(
            "GET",
            "/narwhal/lifecycle",
            f"Returns the {LIFECYCLE_DOCUMENT}: the drain and readmission state of the router, "
            "the restart wave and every engine.",
            table(
                CONTROL_STATUS,
                ("The router controls the fleet, or the request is diagnostic", "200", ""),
                UNAUTHENTICATED,
                NOT_CONTROLLING,
                ("`X-Narwhal-Diagnostic` is not a boolean", "422", ""),
            ),
            group="Lifecycle",
        ),
        Route(
            "POST",
            "/narwhal/lifecycle/drain",
            "Removes engines from new placement until they finish their resident work, and "
            "records the process identity of each engine for its readmission. Every response "
            f"carries the {LIFECYCLE_DOCUMENT}, with `error` set on a refusal.",
            "A drain of one engine lists exactly one engine. A whole-wave drain sets `wave` and "
            "lists every engine of the membership, or none. `engine_restart_policy: whole_wave` "
            "allows only whole-wave drains, and a whole-wave drain needs `restart: true`. "
            "`deadline_s` is positive. A drain of the last schedulable engine must be a "
            "whole-wave drain, and only one lifecycle action runs at a time.\n\n"
            + table(
                STATUS,
                ("The drain started", "200"),
                ("No control token", "401"),
                (
                    "The fleet has no complete `engine_contract`, or a rule above failed",
                    "409",
                ),
                ("The body does not match the request fields", "422"),
                (
                    "The router does not control the fleet, lost control during the drain, "
                    "or could not read the process identity of an engine",
                    "503",
                ),
            ),
            group="Lifecycle",
        ),
        Route(
            "POST",
            "/narwhal/lifecycle/readmit",
            "Validates drained engines and returns them to placement. Every response carries the "
            f"{LIFECYCLE_DOCUMENT}, with `error` set on a refusal.",
            "A readmission of one engine lists exactly one engine and is refused while a "
            "whole-wave drain is active. A whole-wave readmission sets `wave` and lists every "
            "engine of the active wave, or none. Each engine must be `drained` or `blocked`, and "
            "an engine drained for a restart must have a recorded process identity.\n\n"
            + table(
                STATUS,
                ("Every engine passed validation and returned to placement", "200"),
                ("No control token", "401"),
                ("A rule above failed, or an engine failed validation", "409"),
                ("The body does not match the request fields", "422"),
                (
                    "The router does not control the fleet, or lost control during validation",
                    "503",
                ),
            ),
            group="Lifecycle",
        ),
        Route(
            "GET",
            "/narwhal/engines",
            "Returns the membership document: the engines of the fleet and the generation of "
            "the membership. For the document, see [Membership "
            "document](../files/router-state.md#membership-document).",
            table(
                CONTROL_STATUS,
                ("The router controls the fleet", "200", ""),
                UNAUTHENTICATED,
                NOT_CONTROLLING,
            ),
            group="Membership",
        ),
        Route(
            "POST",
            "/narwhal/engines",
            "Validates one engine and adds it to the fleet. The body is one engine entry of "
            "the router fleet file. " + MEMBERSHIP_ERRORS + " `join` reports the checks that "
            "the engine passed and failed.",
            "An engine entry sent over HTTP cannot reference environment variables with "
            "`${...}`.\n\n"
            + table(
                STATUS,
                ("The engine joined", "200"),
                ("No control token", "401"),
                (
                    "The router refused the engine, or the engine failed a check. See "
                    "[Join](../../concepts/engine-lifecycle.md#join)",
                    "409",
                ),
                ("The body is not JSON, or not a valid engine entry", "422"),
                ("The router does not control the fleet, or lost control during the join", "503"),
            ),
            group="Membership",
        ),
        Route(
            "DELETE",
            "/narwhal/engines/{iid}",
            "Drains an engine and removes it from the fleet once its resident work ends. "
            + MEMBERSHIP_ERRORS,
            table(
                STATUS,
                ("The engine left the membership", "200"),
                ("The engine is draining and leaves when its work ends", "202"),
                ("No control token", "401"),
                ("The engine is not in the membership", "404"),
                (
                    "`deadline_s` is not positive, or the router refused the removal. See "
                    "[Leave](../../concepts/engine-lifecycle.md#leave)",
                    "409",
                ),
                ("`deadline_s` is not a number", "422"),
                (
                    "The router does not control the fleet, lost control during the removal, "
                    "or the removal is blocked",
                    "503",
                ),
            ),
            group="Membership",
        ),
        Route(
            "GET",
            "/narwhal/engine-builds",
            f"Returns the {BUILDS_DOCUMENT}: the current engine build, the accepted next build "
            "with the engines bound to it, and the build that each member last attested.",
            table(
                CONTROL_STATUS,
                ("The router controls the fleet", "200", ""),
                UNAUTHENTICATED,
                NOT_CONTROLLING,
            ),
            group="Engine builds",
        ),
        Route(
            "PUT",
            "/narwhal/engine-builds",
            "Accepts a next engine build alongside the current one, bound to the listed engines. "
            "Only a bound engine may attest the next build. "
            + BODY_REFUSALS
            + f" Every other response carries the {BUILDS_DOCUMENT}, with `error` set on a "
            "refusal.",
            "The router checks `contract` under the rules of the fleet file's `engine_contract` "
            "and requires every field that the backend attests. Any field may differ from the "
            "current build except the model and cache-geometry fields: `model_architecture`, "
            "`model_dtype`, `kv_heads`, `head_size`, `hidden_layers` and `kv_cache_dtype`. The "
            "router names the changed field in its refusal, refuses a contract equal to the "
            "current build, and accepts one next build at a time. For a "
            "repeated request with the same contract, the router replaces the bound engines and "
            "refuses to unbind an engine that runs the next build.\n\n"
            + table(
                STATUS,
                ("The router accepted the build", "200"),
                ("No control token", "401"),
                (
                    "The fleet file lacks a complete `engine_contract` or sets "
                    "`recovery.engine_restart_policy` to `whole_wave`, the router runs with a "
                    "lease (`--lease-path`, `--kubernetes-lease` or `--lease-url`) or a standby "
                    "peer (`--standby-of`), the router accepts another next build, or the "
                    "contract or engine list breaks a rule of this route",
                    "409",
                ),
                (
                    "The body does not match the request fields, or its contract or engine IDs "
                    "are invalid",
                    "422",
                ),
                ("The router does not control the fleet", "503"),
            ),
            group="Engine builds",
        ),
        Route(
            "POST",
            "/narwhal/engine-builds/promote",
            "Makes the next engine build the current one if every member runs it. From then "
            "on, the router attests every engine against the promoted contract. " + BUILD_ERRORS,
            table(
                STATUS,
                ("The router promoted the build", "200"),
                ("No control token", "401"),
                (
                    "The router accepts only the current build, a member runs the current build, "
                    "the calibration file is unreadable or lacks the document of the next build, "
                    "or that document fails a check for a member",
                    "409",
                ),
                ("The router does not control the fleet", "503"),
            ),
            group="Engine builds",
        ),
        Route(
            "DELETE",
            "/narwhal/engine-builds",
            "Withdraws the next engine build if every member runs the current build. "
            + BUILD_ERRORS,
            table(
                STATUS,
                ("The router withdrew the build", "200"),
                ("No control token", "401"),
                (
                    "The router accepts only the current build, or a member runs the next build",
                    "409",
                ),
                ("The router does not control the fleet", "503"),
            ),
            group="Engine builds",
        ),
        Route(
            "POST",
            "/narwhal/engine-builds/pair",
            "Validates a prefill and a decode engine of the next engine build and adds both to "
            "the fleet in one generation, or neither. "
            + BODY_REFUSALS
            + " Every other response carries the membership document, with `error` set on a "
            "refusal. The router reports the checks that each engine passed and failed in "
            "`pair`, the prefill engine first.",
            "Each entry is an engine entry of the router fleet file, without environment "
            "variable references. Both engines must be bound to the accepted next build and "
            "attest it. The router runs the join checks on both engines and a fabric check from "
            "the prefill engine to the decode engine. See [Engine "
            "builds](../../concepts/engine-lifecycle.md#engine-builds).\n\n"
            + table(
                STATUS,
                ("Both engines joined", "200"),
                ("No control token", "401"),
                (
                    "The router refused the pair, or an engine failed a check. See [Engine "
                    "builds](../../concepts/engine-lifecycle.md#engine-builds)",
                    "409",
                ),
                (
                    "The body does not match the request fields, an entry is not a valid "
                    "engine entry, or an entry sets the other role",
                    "422",
                ),
                ("The router does not control the fleet, or lost control during the join", "503"),
            ),
            group="Engine builds",
        ),
        Route(
            "GET",
            "/narwhal/targets",
            "Returns one Prometheus HTTP service discovery target group for each engine, with "
            "the labels `iid`, `backend`, `__scheme__` and `__metrics_path__`. When the fleet "
            "sets an engine API key and the backend needs it to read the engine, the target is "
            "the `/v1/engine-metrics` route of the engine's attestation sidecar. Prometheus sends "
            "the control token with each discovery request. For the scrape setup, see [Setting up "
            "monitoring](../../observe/monitoring.md).",
            table(
                CONTROL_STATUS,
                ("The router controls the fleet", "200", ""),
                UNAUTHENTICATED,
                NOT_CONTROLLING,
            ),
            group="Monitoring",
        ),
        Route(
            "GET",
            "/narwhal/handoff",
            "Returns the live [state handoff](../files/router-state.md#state-handoff) of the "
            "router, signed in the `X-Narwhal-Handoff-Signature` header. A standby router reads "
            "it to shadow the primary and sends a new nonce with each request, so that a recorded "
            "response cannot pass as a later one. The response carries `Cache-Control: no-store`, "
            "so that a cache between the routers does not return an earlier response. See "
            "[Signature](../files/router-state.md#signature).",
            table(
                CONTROL_STATUS,
                ("The router controls the fleet", "200", ""),
                UNAUTHENTICATED,
                ("`X-Narwhal-Handoff-Nonce` is not 32 lowercase hexadecimal digits", "422", ""),
                NOT_CONTROLLING,
            ),
            group="Router pair",
        ),
    ),
)

IDENTITY = (
    "The engine process changed, or the sidecar cannot read the engine identity",
    "503",
)

FENCE_REFUSALS = (
    ("`Content-Length` is missing or above 65536 bytes", "413"),
    ("`X-Narwhal-Lease-Epoch` or `X-Narwhal-Fence-At` is missing or malformed", "400"),
    (
        "The signature is not under the engine API key, is more than 30 seconds from the "
        "sidecar's clock, or was accepted before",
        "401",
    ),
    ("`stale_lease_epoch`: the epoch is below the fence", "409"),
)

SIDECAR = Page(
    path="reference/http-api/sidecar.md",
    title="Attestation sidecar routes",
    description=(
        "The attestation, process, residency, host channel adapter (HCA), evidence, metrics, "
        "health and lease fence routes of narwhal-attest, with their fields and status codes."
    ),
    intro=(
        "`narwhal-attest` exposes attestation and monitoring routes for one engine process. It "
        "listens on `127.0.0.1:8010` unless `--host` and `--port` set another address. For how the "
        "router uses it, see [Engine attestation](../../concepts/attestation.md). For the "
        "options, see [`narwhal-attest`](../cli/narwhal-attest.md)."
    ),
    application="sidecar",
    lead=(
        (
            "Engine identity",
            "The sidecar records the identity of the engine process when it starts and is bound "
            "to that process. `/health`, `/v1/attestation`, `/v1/hca`, `/v1/residency` and "
            "`/v1/residency/events` verify the identity on each request and return HTTP 503 when "
            "it has changed or cannot be read. A restarted engine requires a new sidecar. An "
            "error response has the body "
            '`{"detail": "<message>"}`.',
        ),
        (
            "Lease fence",
            "With `--fence-state` and an engine API key, the sidecar maintains a lease fence: the "
            "highest router lease epoch it has accepted, persisted in the `--fence-state` file. "
            "For how "
            "the routers use it, see [Engine-side fence](../../concepts/router-failover.md"
            "#engine-side-fence). Without either, `POST /v1/fence` and `POST "
            "/v1/engine-write/{path}` return HTTP 404.\n\n"
            "A router signs each request to these routes with three headers:\n\n"
            + table(
                ("Header", "Value"),
                ("`X-Narwhal-Lease-Epoch`", "Lease epoch of the router, a positive integer."),
                ("`X-Narwhal-Fence-At`", "Unix time of the signature in seconds."),
                (
                    "`X-Narwhal-Fence-Signature`",
                    "Hexadecimal HMAC-SHA256 under the engine API key of these lines, joined "
                    "by newlines: `narwhal.lease-fence`, `POST`, the route path and query the "
                    "signature covers, the epoch, the `X-Narwhal-Fence-At` value and the "
                    "hexadecimal SHA-256 of the body.",
                ),
            )
            + "\n\nThe signature of `POST /v1/fence` covers `/v1/fence`, and the signature of "
            "`POST /v1/engine-write/{path}` covers the engine route `/{path}` with its query. "
            "The sidecar accepts a signature once while it runs, and only within 30 seconds of "
            "its own clock. The sidecar accepts a request whose epoch is at least the fence, and "
            "persists a higher epoch to the file before it responds. A request with a lower "
            'epoch returns HTTP 409 with `{"detail": "<message>", "code": "stale_lease_epoch", '
            '"epoch": <fence>}`. When the sidecar has a fence, every response of the two routes '
            "carries it in the `X-Narwhal-Lease-Fence` header.",
        ),
    ),
    routes=(
        Route(
            "GET",
            "/health",
            'Returns `{"status": "ok"}` while the engine process is the bound one. On the '
            "engine host, with the default address:\n\n"
            "```bash\ncurl -s http://127.0.0.1:8010/health\n```",
            table(STATUS, ("The engine is the bound process", "200"), IDENTITY),
            group="Process identity",
        ),
        Route(
            "GET",
            "/v1/attestation",
            "Returns the [attestation document](../files/evidence.md#attestation-document) "
            "bound to the current engine identity, signed with the fleet's attestation key over "
            "`nonce`, the sidecar's `--attestation-url` and its engine's URL. A router sends a new "
            "nonce with each request and rejects a response whose signature does not cover it.",
            table(
                STATUS,
                ("The engine is the bound process", "200"),
                ("`nonce` is not 32 to 128 lowercase hex digits", "422"),
                IDENTITY,
            ),
            group="Process identity",
        ),
        Route(
            "GET",
            "/v1/process",
            'Returns `{"process_start_time_seconds": <float>}`, the start time of the engine '
            "process. The sidecar serves the route when it runs with `--engine-container`, "
            "`--engine-pid` or `--engine-pod-container`.",
            table(
                STATUS,
                ("The start time was read", "200"),
                ("The engine process cannot be read", "503"),
            ),
            group="Process identity",
        ),
        Route(
            "GET",
            "/v1/pod-evidence",
            "Returns the pod evidence of a Kubernetes engine pod. The sidecar serves the route "
            "only on Kubernetes, and requires the engine API key in `Authorization` when the "
            "engine has one.",
            table(
                STATUS,
                ("The evidence was read", "200"),
                ("The request does not carry the engine API key", "401"),
                ("The evidence cannot be read", "503"),
            ),
            group="Process identity",
        ),
        Route(
            "GET",
            "/v1/residency",
            "Returns the prefix blocks resident in the engine cache, from the cache events of "
            "the engine. For how placement uses them, see [Prefix "
            "residency](../../concepts/prefix-residency.md).",
            table(
                ("Field", "Type", "Description"),
                ("`known`", "boolean", "Whether the sidecar has the full cache state."),
                ("`reason`", "string", "Reason the cache state is not known."),
                ("`sequence`", "integer or null", "Sequence number of the latest cache event."),
                ("`block_size`", "integer or null", "Tokens in one cache block."),
                (
                    "`groups`",
                    "list of objects",
                    "Each cache group with its `group`, `kind`, `sliding_window`, resident "
                    "block `identities` and count of `unnamed` blocks.",
                ),
                ("`epoch`", "string", "ID of this sidecar process."),
                (
                    "`process_start_time_seconds`",
                    "number",
                    "Start time of the engine process.",
                ),
            )
            + "\n\n"
            + table(
                STATUS,
                ("The snapshot was read", "200"),
                ("The sidecar runs without `--kv-events`", "404"),
                IDENTITY,
            ),
            group="Cache observations",
        ),
        Route(
            "GET",
            "/v1/residency/events",
            "Returns the cache changes after the sequence number `after`, with `epoch`, "
            "`sequence`, `block_size`, `reason` and the list of `changes`. Each change has its "
            "`sequence`, whether it `cleared` the cache, and the identities `stored` and "
            "`removed` in each group. The sidecar keeps the changes of the latest "
            f"{MAX_RETAINED_CHANGES:,} cache-event batches, up to "
            f"{MAX_RETAINED_CHANGE_BLOCKS:,} stored and removed identities in total. Past that "
            "total, the sidecar drops the oldest batches and always keeps the latest one.",
            table(
                STATUS,
                ("The changes were read", "200"),
                ("The sidecar runs without `--kv-events`", "404"),
                (
                    "The sidecar has dropped the changes after `after`, `after` is above the "
                    "latest sequence number, or the cache state is unknown: read `/v1/residency` "
                    "again",
                    "410",
                ),
                ("`after` is missing or not an integer", "422"),
                IDENTITY,
            ),
            group="Cache observations",
        ),
        Route(
            "GET",
            "/v1/hca",
            "Returns the transmit counter of the HCA port that the engine uses for KV transfers, "
            "set by `--hca`.",
            table(
                ("Field", "Type", "Description"),
                ("`device`", "string", "HCA device."),
                ("`port`", "integer", "Port of the device."),
                ("`boot_id`", "string", "Boot ID of the host."),
                ("`host`", "string", "Host of the engine, from `--hca-host`. Absent without it."),
                (
                    "`port_xmit_data`",
                    "integer or null",
                    "`port_xmit_data` counter of the port. `null` when it cannot be read.",
                ),
                (
                    "`counter_error`",
                    "string",
                    "Reason the counter cannot be read. Absent otherwise.",
                ),
                (
                    "`counter_missing`",
                    "boolean",
                    "`true` when the port exists without its counter file. Absent otherwise.",
                ),
            )
            + "\n\n"
            + table(
                STATUS,
                ("The port was read", "200"),
                ("The sidecar runs without `--hca`", "404"),
                IDENTITY,
                ("The port or the boot ID cannot be read", "503"),
            ),
            group="Host channel adapter (HCA) counter",
        ),
        Route(
            "GET",
            "/metrics",
            "Returns the restart counts of the sidecar container and, with `--pod`, of each "
            "container of the engine pod, in the formats of the router's "
            "[`GET /metrics`](inspection.md#get-metrics). For the metrics, see "
            "[Deployment and process metrics](../telemetry/process-metrics.md).",
            group="Metrics",
            summary="The restart counts of this sidecar and its engine pod",
        ),
        Route(
            "GET",
            "/v1/engine-metrics",
            "Returns the metrics of the engine, read from the engine with its API key when the "
            "backend needs the key. Prometheus scrapes this route when the router lists it in "
            "`/narwhal/targets`.",
            table(
                STATUS,
                ("The engine returned its metrics", "200"),
                (
                    "The engine is unreachable or returned another status, or the backend needs "
                    "the key and the engine process changed or cannot be read",
                    "503",
                ),
            ),
            group="Metrics",
        ),
        Route(
            "POST",
            "/v1/fence",
            'Raises the fence to the epoch of the request and returns `{"epoch": <fence>}`. A '
            "router sends it to every sidecar when it claims the lease, before it serves.",
            table(
                STATUS,
                ("The epoch passed the fence", "200"),
                ("The sidecar runs without a fence", "404"),
                *FENCE_REFUSALS,
                ("The fence file cannot be written", "503"),
            ),
            group="Lease fence",
        ),
        Route(
            "POST",
            "/v1/engine-write/{path}",
            "Sends the body to the engine route `/{path}`, with the query and the engine API "
            "key, once the epoch passes the fence, and returns the engine's status and body. "
            "The sidecar sends only the routes that change the role of an engine whose backend "
            "stores the role in the engine: `/pd_role_switch` for SGLang. With a process clock, it "
            "first checks that the engine process is the bound one.",
            table(
                STATUS,
                ("The engine responded", "Engine's status"),
                ("The sidecar runs without a fence", "404"),
                ("The route is not a role write of the backend", "403"),
                *FENCE_REFUSALS,
                (
                    "The engine process changed or cannot be reached, or the fence file cannot "
                    "be written",
                    "503",
                ),
            ),
            group="Lease fence",
        ),
    ),
)

PAGES = (COMPLETIONS, INSPECTION, STATE, CONTROL, SIDECAR)
