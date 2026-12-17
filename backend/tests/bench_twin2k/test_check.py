"""check: the rounds-vs-no-rounds pipeline check. A fake HTTP layer scripts SimSend's API replies and a fake client
stands in for every model; nothing here calls the network, a model or a real SimSend server."""

import asyncio
import csv
import hashlib
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from bench.twin2k import layout
from bench.twin2k.__main__ import build_parser
from bench.twin2k.check import (
    CheckFailed,
    CheckRefused,
    check_base_url,
    check_products,
    run_check,
    shift,
    twitter_messages,
)
from bench.twin2k.prompts import persona_messages
from bench.twin2k.runner import platform_for, price_indices, read_lines
from bench.twin2k.setups import Model, Setup
from bench.twin2k.split import SALT

PRODUCTS = ["loop01", "loop02", "loop03", "loop04"]
SEALED = ["loop03"]
DEV = ["loop01", "loop02", "loop04"]
WORDING = ("Please consider the following product category: {category}. Suppose you are in a grocery store, and you "
           "see the following product in that category: {product}. The product is priced at: {price}. Would you or "
           "would you not purchase this product?")
AFTER_REPLY = "Question 1: Yes, I would buy it."
BEFORE_REPLY = "Question 1: No, not at that price."


# --- Fixtures -----------------------------------------------------------------------------------------------------


def _cells_json() -> dict:
    products, cells = [], []
    for n, pid in enumerate(PRODUCTS, start=1):
        regular = 2.0 * n
        products.append({"id": pid, "name": f"Product {pid}", "regular_price": regular, "category": "Snacks"})
        for i in range(11):
            price = round(regular * 0.2 * i, 2)
            cells.append({"product_id": pid, "price_index": i, "price": price, "wave": "w1_3", "yes": 5, "no": 5})
            cells.append({"product_id": pid, "price_index": i, "price": price + 100, "wave": "w4", "yes": 5, "no": 5})
    return {"products": products, "cells": cells, "experiments": [], "pricing_question": WORDING,
            "pricing_options": [layout.YES_LABEL, layout.NO_LABEL], "respondents_used": 10,
            "respondents_skipped": 0}


@pytest.fixture
def env(tmp_path):
    prepared = tmp_path / "prepared"
    prepared.mkdir()
    (prepared / "cells.json").write_text(json.dumps(_cells_json()))
    sealed = tmp_path / "sealed.json"
    sealed.write_text(json.dumps(SEALED))
    return SimpleNamespace(prepared=prepared, sealed=sealed, runs=tmp_path / "runs", tmp=tmp_path)


def _oasis_profiles():
    """Agents as SimSend's profile maker would make them: individuals, an organisation (gender other), and a
    username pandas reads as a number."""
    from app.services.oasis_profile_generator import OasisAgentProfile
    return [
        OasisAgentProfile(user_id=0, user_name="maria_lopez_42", name="Maria Lopez",
                          bio="Mom of two, budget-minded, loves a good deal. " * 5,  # longer than 150 characters
                          persona="Maria is 41 and works as a nurse.\nShe shops weekly at a discount grocer.",
                          age=41, gender="Female", mbti="ENFJ", country="United States"),
        OasisAgentProfile(user_id=1, user_name="acme_grocers", name="Acme Grocers", bio="A grocery chain.",
                          persona="Acme Grocers is a regional chain.", gender=None),
        OasisAgentProfile(user_id=2, user_name="sam_k", name="Sam K", bio="Just a shopper.", persona="",
                          gender="male"),
        OasisAgentProfile(user_id=3, user_name="lee", name="Lee", bio="Same text.", persona="Same text.",
                          gender="男"),
        OasisAgentProfile(user_id=4, user_name="12345", name="Jo", bio="Retired teacher.",
                          persona="Jo is 70 and lives in Ohio.", age=70, gender="female"),
        OasisAgentProfile(user_id=5, user_name="city_council", name="City Council", bio="Local government.",
                          persona="The council.", gender="other"),
    ]


def _saved_files(tmp_path: Path, profiles) -> tuple[list[dict], list[dict], Path]:
    """What the two profile endpoints return: the saved Reddit JSON, and the Twitter CSV rows as csv.DictReader
    reads them (GET /profiles/realtime?platform=twitter)."""
    from app.services.oasis_profile_generator import OasisProfileGenerator

    tmp_path.mkdir(parents=True, exist_ok=True)
    generator = OasisProfileGenerator(api_key="test-key")
    reddit_path, twitter_path = tmp_path / "reddit_profiles.json", tmp_path / "twitter_profiles.csv"
    generator.save_profiles(profiles, str(reddit_path), platform="reddit")
    generator.save_profiles(profiles, str(twitter_path), platform="twitter")
    reddit = json.loads(reddit_path.read_text(encoding="utf-8"))
    with open(twitter_path, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    return reddit, rows, twitter_path


INDIVIDUALS = [0, 2, 3, 4]  # female, male, male (男), female; 1 and 5 are "other"


def _parse_multipart(body: bytes, content_type: str) -> dict[str, tuple[str | None, bytes]]:
    boundary = re.search(r"boundary=(.+)", content_type).group(1).encode()
    out = {}
    for part in body.split(b"--" + boundary):
        if b"\r\n\r\n" not in part:
            continue
        head, value = part.split(b"\r\n\r\n", 1)
        name = re.search(rb'name="([^"]+)"', head).group(1).decode()
        filename = re.search(rb'filename="([^"]+)"', head)
        out[name] = (filename.group(1).decode() if filename else None, value.removesuffix(b"\r\n"))
    return out


class FakeSimSend:
    """Stands in for urllib: answers like SimSend's API, records every request. Polled stages first say they are
    still working once."""

    def __init__(self, tmp_path: Path, fail=None, run_status=None, env_alive=None):
        self.tmp_path = tmp_path
        self.requests = []  # (method, url, headers, body)
        self.fail = fail or (lambda method, path, n_sim: None)  # -> (status, payload) to fail a request
        self.run_status = run_status
        self.env_alive = env_alive  # sim_id -> bool; default: not alive at the first poll, then alive
        self.stopped = []
        self.n_sim = 0
        self.polls: dict[str, int] = {}
        self.batches = []  # (sim_id, [{agent_id, prompt, platform, sent}])
        self.closed = []
        self.files: dict[str, tuple[list[dict], list[dict]]] = {}
        self.uploads = []  # parsed multipart bodies

    def _reply(self, payload, status=200):
        return status, json.dumps(payload).encode()

    def _poll(self, key, done):
        self.polls[key] = self.polls.get(key, 0) + 1
        return done if self.polls[key] > 1 else None

    def __call__(self, method, url, headers, body, timeout):
        from urllib.parse import parse_qs, urlparse

        from app.api.simulation import optimize_interview_prompt

        self.requests.append((method, url, dict(headers), body))
        parsed = urlparse(url)
        path, query = parsed.path, parse_qs(parsed.query)
        failed = self.fail(method, path, self.n_sim)
        if failed is not None:
            status, payload = failed
            return self._reply(payload, status)
        data = json.loads(body) if body and headers.get("Content-Type") == "application/json" else None
        if path == "/api/graph/ontology/generate":
            self.uploads.append(_parse_multipart(body, headers["Content-Type"]))
            n = len(self.uploads)
            return self._reply({"success": True, "data": {"project_id": f"proj_{n}", "task_id": f"onto_{n}",
                                                          "async": True}}, 202)
        if path.startswith("/api/graph/task/"):
            task_id = path.rsplit("/", 1)[1]
            status = self._poll(task_id, "completed") or "processing"
            return self._reply({"success": True, "data": {"task_id": task_id, "status": status}})
        if path == "/api/graph/build":
            return self._reply({"success": True, "data": {"project_id": data["project_id"],
                                                          "task_id": f"build_{data['project_id']}"}})
        if path == "/api/simulation/create":
            self.n_sim += 1
            sim_id = f"sim_{self.n_sim}"
            self.files[sim_id] = _saved_files(self.tmp_path / sim_id, _oasis_profiles())[:2]
            return self._reply({"success": True, "data": {"simulation_id": sim_id, "status": "created"}})
        if path == "/api/simulation/prepare":
            return self._reply({"success": True, "data": {"simulation_id": data["simulation_id"],
                                                          "task_id": "prep", "status": "preparing"}})
        if path == "/api/simulation/prepare/status":
            status = self._poll("prep:" + data["simulation_id"], "ready") or "processing"
            return self._reply({"success": True, "data": {"status": status, "progress": 50}})
        if path == "/api/simulation/start":
            return self._reply({"success": True, "data": {"simulation_id": data["simulation_id"],
                                                          "runner_status": "running"}})
        m = re.fullmatch(r"/api/simulation/(sim_\d+)/run-status", path)
        if m:
            status = (self.run_status or (lambda sim: self._poll("run:" + sim, "completed") or "running"))(m[1])
            return self._reply({"success": True, "data": {"simulation_id": m[1], "runner_status": status}})
        m = re.fullmatch(r"/api/simulation/(sim_\d+)/profiles", path)
        if m and query == {"platform": ["reddit"]}:
            profiles = self.files[m[1]][0]
            return self._reply({"success": True, "data": {"platform": "reddit", "count": len(profiles),
                                                          "profiles": profiles}})
        m = re.fullmatch(r"/api/simulation/(sim_\d+)/profiles/realtime", path)
        if m and query == {"platform": ["twitter"]}:
            rows = self.files[m[1]][1]
            return self._reply({"success": True, "data": {"platform": "twitter", "count": len(rows),
                                                          "profiles": rows}})
        if path == "/api/simulation/interview/batch":
            items = [{**i, "sent": optimize_interview_prompt(i["prompt"])} for i in data["interviews"]]
            self.batches.append((data["simulation_id"], items))
            results = {f"{i['platform']}_{i['agent_id']}": {"agent_id": i["agent_id"], "response": AFTER_REPLY,
                                                            "platform": i["platform"]} for i in items}
            return self._reply({"success": True, "data": {"success": True, "interviews_count": len(items),
                                                          "result": {"interviews_count": len(results),
                                                                     "results": results}}})
        if path == "/api/simulation/env-status":
            sim = data["simulation_id"]
            alive = (self.env_alive or (lambda s: bool(self._poll("env:" + s, True))))(sim)
            return self._reply({"success": True, "data": {"simulation_id": sim, "env_alive": alive,
                                                          "twitter_available": alive, "reddit_available": alive}})
        if path == "/api/simulation/stop":
            self.stopped.append(data["simulation_id"])
            return self._reply({"success": True, "data": {"simulation_id": data["simulation_id"],
                                                          "runner_status": "stopped"}})
        if path == "/api/simulation/close-env":
            self.closed.append(data["simulation_id"])
            return self._reply({"success": True, "data": {"success": True}})
        return self._reply({"success": False, "error": f"no route {method} {path}"}, 404)


class FakeLLM:
    """A client factory; every client answers BEFORE_REPLY and records the messages it got."""

    def __init__(self, reply=BEFORE_REPLY):
        self.reply = reply
        self.requests = []  # (Model, messages)

    def __call__(self, model: Model):
        fake = self

        async def create(**kwargs):
            fake.requests.append((model, kwargs["messages"]))
            await asyncio.sleep(0)
            out = fake.reply(kwargs["messages"]) if callable(fake.reply) else fake.reply
            if isinstance(out, BaseException):
                raise out
            return SimpleNamespace(model=kwargs["model"],
                                   choices=[SimpleNamespace(message=SimpleNamespace(content=out))],
                                   usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7))

        async def close():
            pass

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=close)


def _setup():
    twitter = Model("http://fake.invalid/v1", "tw-model", "FAKE_KEY_ENV", 1.0, 2.0)
    reddit = Model("http://fake.invalid/v1", "rd-model", "FAKE_KEY_ENV", 1.0, 2.0)
    return Setup("fake", Model("http://fake.invalid/v1", "persona-model", "FAKE_KEY_ENV", 1.0, 2.0), twitter,
                 reddit, concurrency=2)


async def _no_sleep(seconds):
    _no_sleep.calls.append(seconds)


_no_sleep.calls = []


def _check(env, http, llm=None, base_url="http://localhost:5001", rounds=10, **kw):
    llm = llm or FakeLLM()
    run_id = asyncio.run(run_check(base_url, _setup(), env.runs, rounds=rounds, http=http, client_factory=llm,
                                   prepared_dir=env.prepared, sealed_path=env.sealed, sleep=_no_sleep, **kw))
    return run_id, llm


def _paths(http):
    from urllib.parse import urlparse
    return [(m, urlparse(u).path) for m, u, _h, _b in http.requests]


# --- Base URL -----------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("url", ["http://example.com:5001", "http://localhost.example.com", "http://10.0.0.5:5001",
                                 "https://simsend.pro", "http://localhost@evil.example:5001", "ftp://localhost",
                                 "http://0.0.0.0:5001", "localhost:5001"])
def test_refuses_non_local_base_url(env, url):
    http = FakeSimSend(env.tmp)
    with pytest.raises(CheckRefused):
        _check(env, http, base_url=url)
    assert http.requests == []
    assert not env.runs.exists()


@pytest.mark.parametrize("url", ["http://localhost:5001", "http://127.0.0.1:5001", "http://[::1]:5001",
                                 "https://localhost", "http://LOCALHOST:5001/"])
def test_accepts_local_base_url(url):
    assert check_base_url(url) == url.rstrip("/")


# --- Products -----------------------------------------------------------------------------------------------------


def test_check_products_takes_the_first_n_in_split_hash_order():
    ids = [f"p{i:02d}" for i in range(20)]
    ranked = sorted(ids, key=lambda i: hashlib.sha256((SALT + i).encode()).hexdigest())
    assert check_products(list(reversed(ids))) == ranked[:5]
    assert check_products(ids, n=2) == ranked[:2]


# --- The flow -----------------------------------------------------------------------------------------------------


def test_flow_calls_the_endpoints_in_order_with_the_client_header(env):
    http = FakeSimSend(env.tmp)
    _check(env, http, rounds=7)
    paths = _paths(http)
    first_sim = paths[:paths.index(("POST", "/api/simulation/close-env")) + 1]
    assert [p for p in dict.fromkeys(first_sim)] == [
        ("POST", "/api/graph/ontology/generate"), ("GET", "/api/graph/task/onto_1"), ("POST", "/api/graph/build"),
        ("GET", "/api/graph/task/build_proj_1"), ("POST", "/api/simulation/create"),
        ("POST", "/api/simulation/prepare"), ("POST", "/api/simulation/prepare/status"),
        ("POST", "/api/simulation/start"), ("GET", "/api/simulation/sim_1/run-status"),
        ("GET", "/api/simulation/sim_1/profiles"), ("GET", "/api/simulation/sim_1/profiles/realtime"),
        ("POST", "/api/simulation/env-status"), ("POST", "/api/simulation/interview/batch"),
        ("POST", "/api/simulation/close-env")]
    assert all(h["X-SimSend-Client"] == "1" for _m, _u, h, _b in http.requests)
    starts = [json.loads(b) for m, u, h, b in http.requests if u.endswith("/api/simulation/start")]
    assert starts[0] == {"simulation_id": "sim_1", "platform": "parallel", "max_rounds": 7}
    assert len(http.closed) == 3  # one simulation per development product
    assert set(_no_sleep.calls) == {5}
    assert http.stopped == []  # a finished run is closed, not stopped


def test_brief_is_rendered_per_product_and_uploaded_as_brief_md(env):
    http = FakeSimSend(env.tmp)
    _check(env, http)
    order = check_products(DEV)
    for upload, product_id in zip(http.uploads, order):
        filename, content = upload["files"]
        assert filename == "brief.md"
        text = content.decode("utf-8")
        n = PRODUCTS.index(product_id) + 1
        assert f"Product {product_id}" in text and "Snacks" in text and f"${2.0 * n:.2f}" in text
        assert "$" + "name" not in text and "${" not in text  # every placeholder filled
        assert upload["simulation_requirement"][1]
        assert product_id in upload["project_name"][1].decode()


def test_only_individuals_are_interviewed(env):
    http = FakeSimSend(env.tmp)
    run_id, llm = _check(env, http)
    for sim_id, items in http.batches:
        assert sorted(i["agent_id"] for i in items) == INDIVIDUALS
    assert len(llm.requests) == len(INDIVIDUALS) * 3
    lines = read_lines(env.runs)
    assert {x["agent_id"] for x in lines} == set(INDIVIDUALS)
    assert {x["condition"] for x in lines} == {"check-after", "check-before"}
    assert len(lines) == 2 * len(INDIVIDUALS) * 3
    assert all(x["run_id"] == run_id and x["sim_id"].startswith("sim_") for x in lines)


def test_each_agent_gets_one_seeded_price_and_platform(env):
    http = FakeSimSend(env.tmp)
    _check(env, http)
    positions = {pid: pos for pos, pid in enumerate(sorted(PRODUCTS))}
    lines = read_lines(env.runs)
    for x in lines:
        index = price_indices(x["agent_id"], positions[x["product_id"]], 1)[0]
        assert x["price_index"] == index
        assert x["platform"] == platform_for(x["agent_id"], f"{x['product_id']}:{index}")
    by_sim = {sim: {i["agent_id"]: i["platform"] for i in items} for sim, items in http.batches}
    for x in lines:
        assert by_sim[x["sim_id"]][x["agent_id"]] == x["platform"]


def test_both_sides_get_identical_prompt_text(env):
    """The after-side batch prompt, as the server prefixes it, is the before-side user message; and the before side's
    system messages are the agent's own on that platform."""
    http = FakeSimSend(env.tmp)
    _, llm = _check(env, http)
    sent_before = [messages for _model, messages in llm.requests]
    for sim_id, items in http.batches:
        reddit, rows = http.files[sim_id]
        for item in items:
            i = item["agent_id"]
            if item["platform"] == "reddit":
                expected = persona_messages(reddit[i], "reddit", item["sent"])
            else:
                expected = twitter_messages(rows, i, item["sent"])
            assert expected in sent_before
            assert expected[-1]["content"] == item["sent"]
    models = {(m.model, messages[-1]["content"]) for m, messages in llm.requests}
    for sim_id, items in http.batches:
        for item in items:
            assert ({"twitter": "tw-model", "reddit": "rd-model"}[item["platform"]], item["sent"]) in models


def test_answers_and_fields_of_the_lines(env):
    http = FakeSimSend(env.tmp)
    _check(env, http)
    lines = read_lines(env.runs)
    after = [x for x in lines if x["condition"] == "check-after"]
    before = [x for x in lines if x["condition"] == "check-before"]
    assert {x["answer"] for x in after} == {layout.YES_LABEL}
    assert {x["answer"] for x in before} == {layout.NO_LABEL}
    assert {x["raw"] for x in after} == {AFTER_REPLY}
    assert all(x["status"] == "ok" and x["sealed"] is False and x["fingerprint"] and x["prompt_hash"]
               for x in lines)
    assert {x["key"] for x in after} == {x["key"] for x in before}
    assert all(x["simsend_url"] == "http://localhost:5001" and x["rounds"] == 10 for x in lines)
    s = shift(lines)
    assert s["n_pairs"] == len(INDIVIDUALS) * 3
    assert s["diff"] == pytest.approx(1.0)


def test_missing_interview_answer_is_an_error_line(env):
    http = FakeSimSend(env.tmp)
    original = http.__call__

    def call(method, url, headers, body, timeout):
        status, payload = original(method, url, headers, body, timeout)
        if url.endswith("/interview/batch"):
            data = json.loads(payload)
            for r in data["data"]["result"]["results"].values():
                if r["agent_id"] == 0:
                    r["response"] = None
                    r["error"] = "No interview response recorded"
            payload = json.dumps(data).encode()
        return status, payload

    _check(env, call)
    lines = read_lines(env.runs)
    errors = [x for x in lines if x["status"] == "error"]
    assert errors and {(x["agent_id"], x["condition"]) for x in errors} == {(0, "check-after")}
    assert shift(lines)["n_pairs"] == (len(INDIVIDUALS) - 1) * 3


def test_stage_cap_stops_polling_and_closes_the_env(env):
    http = FakeSimSend(env.tmp, run_status=lambda sim: "running")
    now = [0.0]

    async def sleep(seconds):
        now[0] += seconds

    with pytest.raises(CheckFailed, match="30"):
        asyncio.run(run_check("http://localhost:5001", _setup(), env.runs, http=http, client_factory=FakeLLM(),
                              prepared_dir=env.prepared, sealed_path=env.sealed, sleep=sleep,
                              clock=lambda: now[0]))
    assert http.closed == ["sim_1"] and http.stopped == ["sim_1"]
    assert _stop_then_close(http)
    polls = [u for _m, u, _h, _b in http.requests if u.endswith("/run-status")]
    assert 300 <= len(polls) <= 362  # every 5 s for 30 minutes


def _stop_then_close(http) -> bool:
    paths = [p for _m, p in _paths(http)]
    return paths.index("/api/simulation/stop") < paths.index("/api/simulation/close-env")


def test_failed_stage_stops_the_check(env):
    http = FakeSimSend(env.tmp, run_status=lambda sim: "failed")
    with pytest.raises(CheckFailed, match="failed"):
        _check(env, http)
    assert http.closed == ["sim_1"] and http.stopped == ["sim_1"]
    assert _stop_then_close(http)
    assert json.loads(next(b for _m, u, _h, b in http.requests if u.endswith("/stop"))) == {"simulation_id": "sim_1"}


@pytest.mark.parametrize("interrupt", [KeyboardInterrupt, asyncio.CancelledError])
def test_interrupted_run_is_stopped_then_closed(env, interrupt):
    http = FakeSimSend(env.tmp)

    async def sleep(seconds):
        if http.requests[-1][1].endswith("/run-status"):
            raise interrupt()  # Ctrl-C while the rounds run

    with pytest.raises(interrupt):
        asyncio.run(run_check("http://localhost:5001", _setup(), env.runs, http=http, client_factory=FakeLLM(),
                              prepared_dir=env.prepared, sealed_path=env.sealed, sleep=sleep))
    assert http.stopped == ["sim_1"] and http.closed == ["sim_1"]
    assert _stop_then_close(http)
    assert not any(u.endswith("/interview/batch") for _m, u, _h, _b in http.requests)


def test_a_failed_stop_does_not_hide_the_failure(env, capsys):
    http = FakeSimSend(env.tmp, run_status=lambda sim: "failed", fail=lambda method, path, n_sim: (
        (400, {"success": False, "error": "not running"}) if path.endswith("/stop") else None))
    with pytest.raises(CheckFailed, match="simulation run failed"):
        _check(env, http)
    assert http.closed == ["sim_1"]
    assert "not running" in capsys.readouterr().out


def test_waits_for_the_env_to_be_alive_before_interviewing(env):
    http = FakeSimSend(env.tmp)
    _check(env, http)
    paths = [p for _m, p in _paths(http)]
    first_batch = paths.index("/api/simulation/interview/batch")
    status = [i for i, p in enumerate(paths) if p == "/api/simulation/env-status"]
    assert len([i for i in status if i < first_batch]) == 2  # not alive at the first poll, alive at the second
    bodies = [json.loads(b) for _m, u, _h, b in http.requests if u.endswith("/env-status")]
    assert bodies[0] == {"simulation_id": "sim_1"}


def test_env_never_alive_stops_after_the_cap_without_interviewing(env):
    http = FakeSimSend(env.tmp, env_alive=lambda sim: False)
    now = [0.0]

    async def sleep(seconds):
        assert seconds == 5
        now[0] += seconds

    with pytest.raises(CheckFailed, match="30 minutes"):
        asyncio.run(run_check("http://localhost:5001", _setup(), env.runs, http=http, client_factory=FakeLLM(),
                              prepared_dir=env.prepared, sealed_path=env.sealed, sleep=sleep,
                              clock=lambda: now[0]))
    assert not any(u.endswith("/interview/batch") for _m, u, _h, _b in http.requests)
    assert http.closed == ["sim_1"]


def test_cli_check_refuses_a_setup_other_than_env(monkeypatch, capsys):
    from bench.twin2k import __main__ as cli

    def boom(*a, **kw):
        raise AssertionError("must stop before loading a setup or running the check")

    monkeypatch.setattr("bench.twin2k.setups.load_setup", boom)
    monkeypatch.setattr("bench.twin2k.check.run_check", boom)
    assert cli.main(["check", "--setup", "mistral-prod"]) == 1
    err = capsys.readouterr().err
    assert "--setup env" in err and "mistral-prod" in err


def test_resume_skips_finished_product(env):
    order = check_products(DEV)
    # The second product's batch interview fails: the check stops after the first product is finished.
    failing = FakeSimSend(env.tmp / "a", fail=lambda method, path, n_sim: (
        (500, {"success": False, "error": "boom"}) if path.endswith("/interview/batch") and n_sim == 2 else None))
    with pytest.raises(CheckFailed, match="boom"):
        _check(env, failing)
    assert failing.closed == ["sim_1", "sim_2"]
    assert {x["product_id"] for x in read_lines(env.runs)} == {order[0]}

    http = FakeSimSend(env.tmp / "b")
    _check(env, http)
    names = [u["project_name"][1].decode() for u in http.uploads]
    assert len(names) == 2 and all(order[0] not in n for n in names)
    assert {x["product_id"] for x in read_lines(env.runs)} == set(order)

    again = FakeSimSend(env.tmp / "c")
    _check(env, again)
    assert again.requests == []


# --- Twitter persona from the CSV ---------------------------------------------------------------------------------


class _Captured(Exception):
    def __init__(self, messages):
        super().__init__("captured")
        self.messages = messages


def test_twitter_before_side_matches_oasis_from_csv(tmp_path, monkeypatch):
    """The before side's Twitter messages equal what OASIS's SocialAgent sends, built from SimSend's own CSV."""
    from oasis import generate_twitter_agent_graph

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-dummy")
    profiles = _oasis_profiles()
    _reddit, rows, path = _saved_files(tmp_path, profiles)
    graph = asyncio.run(generate_twitter_agent_graph(profile_path=str(path)))
    for i in range(len(profiles)):
        agent = graph.get_agent(i)

        async def capture(*args, openai_messages=None, **kwargs):
            raise _Captured(openai_messages)

        monkeypatch.setattr(agent, "_aget_model_response", capture)
        with pytest.raises(_Captured) as caught:
            asyncio.run(agent.perform_interview("Q?"))
        assert twitter_messages(rows, i, "Q?") == caught.value.messages
    # The Reddit JSON cuts the bio to 150 characters, so it could not rebuild agent 0's Twitter message.
    assert len(_reddit[0]["bio"]) == 150 and len(rows[0]["description"]) > 150


# --- Shift --------------------------------------------------------------------------------------------------------


def _pairs(n, ups, downs):
    lines = []
    for i in range(n):
        if i < ups:
            before, after = layout.NO_LABEL, layout.YES_LABEL
        elif i < ups + downs:
            before, after = layout.YES_LABEL, layout.NO_LABEL
        else:
            before = after = layout.YES_LABEL if i % 2 else layout.NO_LABEL
        for condition, answer in (("check-before", before), ("check-after", after)):
            lines.append({"condition": condition, "fingerprint": "f", "prompt_hash": "h", "crowd_hash": None,
                          "key": f"sim_1:{i}", "sim_id": "sim_1", "agent_id": i, "product_id": "loop01",
                          "status": "ok", "answer": answer})
    return lines


def test_shift_counts_rule():
    big = shift(_pairs(100, 10, 0))
    assert big["diff"] == pytest.approx(0.10) and big["n_pairs"] == 100
    assert big["low"] > 0 and big["counts"] is True
    small = shift(_pairs(100, 3, 0))
    assert small["diff"] == pytest.approx(0.03) and small["counts"] is False
    crossing = shift(_pairs(100, 20, 12))
    assert crossing["diff"] == pytest.approx(0.08)
    assert crossing["low"] < 0 < crossing["high"] and crossing["counts"] is False
    down = shift(_pairs(100, 0, 10))
    assert down["diff"] == pytest.approx(-0.10) and down["high"] < 0 and down["counts"] is True


def test_shift_is_seeded_and_pairs_only_answered_agents():
    lines = _pairs(60, 10, 2)
    assert shift(lines) == shift(lines)
    lines.append({**lines[0], "status": "unreadable", "answer": None})  # a later line for the same key counts
    assert shift(lines)["n_pairs"] == 59
    assert shift([])["n_pairs"] == 0 and shift([])["counts"] is False


# --- Report and command line --------------------------------------------------------------------------------------


def test_report_shows_the_shift(env):
    from bench.twin2k.report import build_report

    http = FakeSimSend(env.tmp)
    run_id, _ = _check(env, http)
    path = build_report([run_id], env.runs, env.tmp / "reports", prepared_dir=env.prepared,
                        crowd_dir=env.tmp / "crowds", sealed_path=env.sealed, b=20)
    text = path.read_text(encoding="utf-8")
    section = text.split("### Pipeline check", 1)[1].split("##", 1)[0]
    assert "12 paired answers" in section
    assert "+100.0" in section
    assert "**The rounds move purchase answers" in section


def test_cli_check_defaults():
    args = build_parser().parse_args(["check"])
    assert (args.base_url, args.setup, args.rounds) == ("http://localhost:5001", "env", 10)
    args = build_parser().parse_args(["check", "--base-url", "http://127.0.0.1:8000", "--setup", "prod",
                                      "--rounds", "3"])
    assert (args.base_url, args.setup, args.rounds) == ("http://127.0.0.1:8000", "prod", 3)


def test_urllib_send_uses_no_proxy_and_follows_no_redirect(monkeypatch):
    import urllib.request

    from bench.twin2k import check

    seen = {}

    class Response:
        status = 200

        def read(self):
            return b'{"success": true, "data": {}}'

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class Opener:
        def open(self, request, timeout):
            seen.update(url=request.full_url, method=request.get_method(), headers=dict(request.header_items()),
                        timeout=timeout)
            return Response()

    def build_opener(*handlers):
        seen["handlers"] = handlers
        return Opener()

    monkeypatch.setattr(urllib.request, "build_opener", build_opener)
    status, body = check.urllib_send("GET", "http://localhost:5001/api/x", {"X-SimSend-Client": "1"}, None, 7)
    assert status == 200 and json.loads(body)["success"] is True
    proxy = [h for h in seen["handlers"] if isinstance(h, urllib.request.ProxyHandler)]
    assert proxy and proxy[0].proxies == {}
    redirect = [h for h in seen["handlers"] if isinstance(h, urllib.request.HTTPRedirectHandler)]
    assert redirect and redirect[0].redirect_request(None, None, 302, "Found", {}, "http://evil.example/") is None
    assert seen["method"] == "GET" and seen["timeout"] == 7
    assert seen["headers"].get("X-simsend-client") == "1"
