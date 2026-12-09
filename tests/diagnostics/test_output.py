"""Tests for the output check on split requests."""

from __future__ import annotations

import json
import re

import httpx
import pytest

from narwhal.diagnostics.check import output
from narwhal.diagnostics.check.output import OutputCheck, PromptMaker, has_code, prompt_lengths
from narwhal.profiling.calibration import CalibrationCheck

START = 1
ROUTER = "http://router:8000"
STATE = {"pools": {"prefill": ["p0"], "decode": ["d0"]}, "ejected": []}
CODE = re.compile(r"The secret code is (\d{8})\.")


def tokens(text: str) -> list[int]:
    """One token for each character."""
    return [ord(letter) for letter in text]


async def tokenize(text: str, *, special: bool = False) -> list[int]:
    """Tokens of a text, after a start token for a prompt with special tokens."""
    return [START, *tokens(text)] if special else tokens(text)


def code(body: dict) -> str:
    """Code in the prompt of a completion request."""
    found = CODE.search("".join(map(chr, body["prompt"])))
    assert found is not None
    return found[1]


class FakeFleet:
    """Router and engines that repeat the code of each prompt."""

    def __init__(self, journal) -> None:
        self.journal = journal
        journal.touch()
        self.alone = code
        self.split = code
        self.row = {"prefill_iid": "p0", "decode_iid": "d0", "attempts": 1}
        self.refusals = 0
        self.lengths: set[int] = set()
        self.routed = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        """Response of the router or an engine."""
        path = request.url.path
        if path == "/narwhal/state":
            return httpx.Response(200, json=STATE)
        if path == "/metrics":
            return httpx.Response(200, text='vllm:cache_config_info{block_size="128"} 1.0\n')
        body = json.loads(request.content)
        if path == "/tokenize":
            special = body.get("add_special_tokens", True)
            found = [START, *tokens(body["prompt"])] if special else tokens(body["prompt"])
            return httpx.Response(200, json={"count": len(found), "tokens": found})
        if request.url.host == "router":
            self.routed += 1
            if self.routed <= self.refusals:
                return httpx.Response(429, json={"error": {"message": "busy"}})
            self.lengths.add(len(body["prompt"]))
            if self.row is not None:
                row = {"client_rid": request.headers["x-request-id"], **self.row}
                with self.journal.open("a") as journal:
                    journal.write(json.dumps(row) + "\n")
            text = self.split(body)
        else:
            text = self.alone(body)
            if "bootstrap_room" in body:
                # A prefill engine returns only the next token.
                assert body["max_tokens"] == 1
                answer = f" {text}"
                written = "".join(map(chr, body["prompt"])).rpartition("The secret code is")[2]
                text = answer[len(written)]
                choice = {"text": text, "token_ids": tokens(text)}
                return httpx.Response(200, json={"choices": [choice]})
        return httpx.Response(200, json={"choices": [{"text": f" {text}."}]})


@pytest.fixture
def fake(tmp_path):
    """Fleet whose responses contain the codes."""
    return FakeFleet(tmp_path / "journal.jsonl")


@pytest.fixture
def check(load_fleet, fleet, fake, monkeypatch):
    """Output check of eight requests against the fake fleet."""

    async def calibrated(*args, **kwargs):
        return CalibrationCheck("measured", longest_input_tokens=1000)

    monkeypatch.setattr(output, "verify_calibration", calibrated)
    monkeypatch.setattr(output, "JOURNAL_WAIT_S", 0.0)
    monkeypatch.setattr(output, "REFUSAL_WAIT_S", 0.0)
    monkeypatch.setenv("NARWHAL_ROUTER_TOKEN", "a" * 64)
    return OutputCheck(
        load_fleet(fleet), ROUTER, fake.journal, 8, transport=httpx.MockTransport(fake)
    )


@pytest.mark.parametrize(
    ("block", "lengths"),
    [(16, (255, 256, 257)), (1, (255, 256, 257)), (512, (511, 512, 513)), (48, (287, 288, 289))],
)
def test_prompt_lengths_surround_block_boundary(block, lengths):
    assert prompt_lengths(block, 8000) == (*lengths, 7938)


@pytest.mark.anyio
async def test_prompt_has_exact_length_and_unique_code():
    maker = PromptMaker(tokenize)

    prompts = [await maker.make(400) for _ in range(20)]

    assert {len(prompt.tokens) for prompt in prompts} == {400}
    assert {prompt.tokens[0] for prompt in prompts} == {START}
    assert len({prompt.code for prompt in prompts}) == 20
    assert [code({"prompt": prompt.tokens}) for prompt in prompts] == [p.code for p in prompts]
    assert len({prompt.tokens.index(ord("\n")) for prompt in prompts}) > 1


@pytest.mark.anyio
async def test_check_passes_when_codes_match(check, fake, capsys):
    assert await check.run() == 0

    assert "8 of 8 split requests returned their codes" in capsys.readouterr().out
    assert fake.lengths == {255, 256, 257, 938}


@pytest.mark.anyio
async def test_sglang_prefill_engine_is_read_token_by_token(
    load_fleet, fleet, fake, check, monkeypatch
):
    async def block(*args):
        return 1

    monkeypatch.setattr(output, "cache_block_tokens", block)
    cfg = load_fleet(fleet, {"engine.backend": "sglang"})

    assert await OutputCheck(cfg, ROUTER, fake.journal, 8, transport=check.transport).run() == 0

    assert fake.lengths == {255, 256, 257, 938}


@pytest.mark.anyio
async def test_check_retries_refused_requests(check, fake):
    fake.refusals = 3

    assert await check.run() == 0

    assert fake.routed == 11


@pytest.mark.parametrize(
    ("text", "found"),
    [(" 12345678.", True), ("1234 5678", True), ("12,345,678", True), ("1234567", False)],
)
def test_has_code_ignores_separators(text, found):
    assert has_code(text, "12345678") is found


@pytest.mark.anyio
async def test_check_fails_on_wrong_code(check, fake, capsys):
    fake.split = lambda body: "00000000"

    assert await check.run() == 1

    assert "8 of 8 prompts through the router did not return their code" in capsys.readouterr().out


@pytest.mark.anyio
async def test_missing_code_on_one_engine_is_invalid(check, fake, capsys):
    fake.alone = lambda body: "unknown"

    assert await check.run() == 1

    assert (
        "invalid run: 8 of 8 prompts to p0 alone did not return their code"
        in capsys.readouterr().out
    )
    assert fake.routed == 0


@pytest.mark.parametrize(
    ("row", "problem"),
    [
        ({"prefill_iid": "d0", "decode_iid": "d0", "attempts": 1}, "only 0 of 8 requests"),
        ({"prefill_iid": "p0", "decode_iid": "d0", "attempts": 2}, "only 0 of 8 requests"),
        (None, "has no row for 8 requests"),
    ],
    ids=["one-engine", "retried", "no-rows"],
)
@pytest.mark.anyio
async def test_check_counts_only_split_requests(check, fake, capsys, row, problem):
    fake.row = row

    assert await check.run() == 1

    assert problem in capsys.readouterr().out


@pytest.mark.anyio
async def test_check_requires_journal_file(check, fake):
    fake.journal.unlink()

    with pytest.raises(ValueError, match="is not a journal file"):
        await check.run()


@pytest.mark.anyio
async def test_check_raises_runtime_error_when_engine_reports_no_block_size(check, monkeypatch):
    async def missing(*args):
        return None

    monkeypatch.setattr(output, "cache_block_tokens", missing)

    with pytest.raises(RuntimeError, match="didn't report a KV block size"):
        await check.run()
