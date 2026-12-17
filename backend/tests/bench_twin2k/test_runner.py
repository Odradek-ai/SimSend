"""run: planning, resume, sealed rules and the cost stop. A fake client stands in for every model; nothing here
calls a real model or the network."""

import asyncio
import json
from collections import Counter
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from bench.twin2k import layout
from bench.twin2k.__main__ import build_parser, default_crowd
from bench.twin2k.runner import (
    CONDITIONS,
    RunRefused,
    estimate_cost,
    experiment_arm_for,
    plan_calls,
    planned_keys,
    platform_for,
    price_indices,
    price_slots,
    read_lines,
    run,
)
from bench.twin2k.setups import Model, Setup
from bench.twin2k.split import load_prepared

PRODUCTS = ["loop01", "loop02", "loop03", "loop04"]
SEALED = ["loop03"]
DEV = ["loop01", "loop02", "loop04"]
N_PERSONAS = 4
N_EXPERIMENTS = 2
WORDING = ("Please consider the following product category: {category}. Suppose you are in a grocery store, and you "
           "see the following product in that category: {product}. The product is priced at: {price}. Would you or "
           "would you not purchase this product?")


# --- Fixtures -----------------------------------------------------------------------------------------------------


def _cells_json() -> dict:
    products, cells = [], []
    for n, pid in enumerate(PRODUCTS, start=1):
        regular = 2.0 * n
        products.append({"id": pid, "name": f"Product {pid}", "regular_price": regular, "category": "Snacks"})
        for i in range(11):
            price = round(regular * 0.2 * i, 2)
            cells.append({"product_id": pid, "price_index": i, "price": price, "wave": "w1_3", "yes": 5, "no": 5})
            # w4 prices are deliberately different, so a run that reads them would show it.
            cells.append({"product_id": pid, "price_index": i, "price": price + 100, "wave": "w4", "yes": 5, "no": 5})
    arm = lambda exp, cond, text, options, counts, values: {  # noqa: E731
        "experiment": exp, "condition": cond, "question_text": text, "options": options, "counts": counts,
        "values": values}
    experiments = [
        {"id": "absolute_relative", "kind": "choice", "arms": [
            arm("absolute_relative", "cheap", "Would you drive 20 minutes to save $5 on a $15 calculator?",
                ["Yes", "No"], {"Yes": 6, "No": 4}, None),
            arm("absolute_relative", "dear", "Would you drive 20 minutes to save $5 on a $125 jacket?",
                ["Yes", "No"], {"Yes": 3, "No": 7}, None),
        ]},
        {"id": "anchoring_redwood", "kind": "numeric", "arms": [
            arm("anchoring_redwood", "low", "How tall is the tallest redwood, in feet?", [], None, [100.0, 200.0]),
            arm("anchoring_redwood", "high", "How tall is the tallest redwood, in feet?", [], None, [900.0, 1200.0]),
        ]},
    ]
    return {"products": products, "cells": cells, "experiments": experiments, "pricing_question": WORDING,
            "pricing_options": [layout.YES_LABEL, layout.NO_LABEL], "respondents_used": 10,
            "respondents_skipped": 0}


def _profile(pid: int) -> dict:
    return {"user_id": pid, "username": f"shopper_{pid}", "name": f"Shopper {pid}", "bio": f"Shopper number {pid}.",
            "persona": f"Shopper {pid} buys groceries every week.", "karma": 1000, "created_at": "2026-12-17",
            "age": 30 + pid, "gender": "female" if pid % 2 else "male", "mbti": "ISTJ", "country": "United States",
            "profession": "Clerk", "interested_topics": ["groceries"]}


def _write_crowd(directory: Path, crowd_hash: str, n: int = N_PERSONAS, p_hash: str | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"personas-{crowd_hash}.jsonl"
    with open(path, "w") as fh:
        for pid in range(n):
            fh.write(json.dumps({"persona_id": pid, "entity_uuid": f"e{pid % 2}", "entity_name": f"E{pid % 2}",
                                 "entity_type": "Shopper", "profile": _profile(pid)}) + "\n")
    from bench.twin2k.prompts import prompt_hash
    meta = {"hash": crowd_hash, "n": n, "prompt_hash": prompt_hash() if p_hash is None else p_hash}
    (directory / f"personas-{crowd_hash}.meta.json").write_text(json.dumps(meta))
    return path


@pytest.fixture
def env(tmp_path):
    prepared = tmp_path / "prepared"
    prepared.mkdir()
    (prepared / "cells.json").write_text(json.dumps(_cells_json()))
    sealed = tmp_path / "sealed.json"
    sealed.write_text(json.dumps(SEALED))
    crowd = _write_crowd(tmp_path / "crowds", "aaaa1111")
    return SimpleNamespace(prepared=prepared, sealed=sealed, crowd=crowd, runs=tmp_path / "runs", tmp=tmp_path)


def _model(name="small-model", price_in=1.0, price_out=2.0, base_url="http://fake.invalid/v1"):
    return Model(base_url, name, "FAKE_KEY_ENV", price_in, price_out)


def _setup(twitter=None, reddit=None, name="fake"):
    twitter = twitter or _model()
    return Setup(name, _model("persona-model"), twitter, reddit or twitter, concurrency=2)


def _user_text(messages) -> str:
    return messages[-1]["content"]


def default_reply(messages) -> str:
    text = _user_text(messages)
    if "percentage of US adults" in text:
        return "35"
    if "Start your answer with a number." in text:
        return "Question 1: About 1,000 feet."
    return "Question 1: Yes, I would buy it at that price."


class FakeLLM:
    """A client factory. Each created client answers with reply(messages); a reply that is an Exception is raised."""

    def __init__(self, reply=default_reply, returned_model=None):
        self.reply = reply
        self.returned_model = returned_model
        self.requests = []  # (Model, kwargs)
        self.models = []
        self.closed = 0

    def __call__(self, model: Model):
        self.models.append(model)
        fake = self

        async def create(**kwargs):
            fake.requests.append((model, kwargs))
            await asyncio.sleep(0)
            out = fake.reply(kwargs["messages"])
            if isinstance(out, BaseException):
                raise out
            return SimpleNamespace(
                model=fake.returned_model or kwargs["model"],
                choices=[SimpleNamespace(message=SimpleNamespace(content=out))],
                usage=SimpleNamespace(prompt_tokens=11, completion_tokens=7),
            )

        async def close():
            fake.closed += 1

        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=close)


def _run(env, condition="crowd", setups=None, sealed=False, max_cost=1000.0, yes=True, fake=None, crowd=None,
         resume=None):
    fake = fake if fake is not None else FakeLLM()
    run_id = asyncio.run(run(condition, setups or [_setup()], sealed, max_cost, yes, env.runs, fake,
                             prepared_dir=env.prepared, crowd_path=crowd or env.crowd, sealed_path=env.sealed,
                             resume=resume))
    return run_id, fake


def _lines(env, run_id):
    path = env.runs / f"{run_id}.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def _expected_calls(products, experiments=N_EXPERIMENTS, personas=N_PERSONAS):
    return personas * (len(products) * 3 + experiments)


# --- Assignment ---------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("start", [0, 5, 300])
def test_price_indices_cover_all_points_evenly(start):
    for pos in range(40):
        counts = Counter(i for pid in range(start, start + 11) for i in price_indices(pid, pos))
        assert counts == {i: 3 for i in range(11)}


def test_price_indices_are_distinct_per_persona_and_follow_the_formula():
    assert price_indices(2, 1) == [(6 + j + 7) % 11 for j in range(3)]
    for pid in range(30):
        assert len(set(price_indices(pid, 3))) == 3
    assert price_indices(4, 2, k=1) == [(12 + 14) % 11]


def _round_robin_crowd(n: int, n_entities: int) -> list[dict]:
    """Personas spread over entities the way crowd.build_crowd does it: persona i belongs to entity i % E."""
    return [{"persona_id": pid, "entity_uuid": f"e{pid % n_entities}", "profile": _profile(pid)} for pid in range(n)]


@pytest.mark.parametrize("n_entities", range(5, 26))
def test_every_entity_sees_every_price_and_prices_stay_even(n_entities):
    crowd = _round_robin_crowd(300, n_entities)
    slots = price_slots(crowd)
    assert sorted(slots.values()) == list(range(300))
    for pos in range(40):
        seen: dict[str, set[int]] = {}
        counts = Counter()
        for r in crowd:
            indices = price_indices(slots[r["persona_id"]], pos)
            seen.setdefault(r["entity_uuid"], set()).update(indices)
            counts.update(indices)
        assert all(points == set(range(11)) for points in seen.values()), (n_entities, pos)
        assert set(counts) == set(range(11)) and max(counts.values()) - min(counts.values()) <= 1


@pytest.mark.parametrize("n_entities", [11, 22])
def test_planned_calls_cover_every_price_per_entity(env, n_entities):
    """E a multiple of 11 used to lock each entity to 3 of the 11 prices."""
    crowd = _round_robin_crowd(300, n_entities)
    calls = plan_calls("faceless", load_prepared(env.prepared), crowd, DEV, _setup())
    entity = {r["persona_id"]: r["entity_uuid"] for r in crowd}
    seen: dict[tuple[str, str], set[int]] = {}
    for c in calls:
        if c.meta["product_id"]:
            seen.setdefault((entity[c.meta["persona_id"]], c.meta["product_id"]), set()).add(c.meta["price_index"])
    assert len(seen) == n_entities * len(DEV)
    assert all(points == set(range(11)) for points in seen.values())


def test_price_slots_order_by_entity_then_persona():
    crowd = [{"persona_id": pid, "entity_uuid": f"e{pid % 3}"} for pid in range(7)]
    # e0: 0, 3, 6; e1: 1, 4; e2: 2, 5
    assert price_slots(crowd) == {0: 0, 3: 1, 6: 2, 1: 3, 4: 4, 2: 5, 5: 6}


def test_platform_split_is_roughly_even_and_stable():
    picks = [platform_for(pid, f"loop{p:02d}:{i}") for pid in range(300) for p in range(1, 5) for i in range(3)]
    assert set(picks) == {"twitter", "reddit"}
    share = picks.count("twitter") / len(picks)
    assert 0.45 < share < 0.55
    assert picks == [platform_for(pid, f"loop{p:02d}:{i}") for pid in range(300) for p in range(1, 5)
                     for i in range(3)]


def test_platform_is_even_hash_rule():
    import hashlib
    for pid in range(20):
        even = int(hashlib.sha256(f"{pid}:k".encode()).hexdigest(), 16) % 2 == 0
        assert platform_for(pid, "k") == ("twitter" if even else "reddit")


def test_experiment_arm_is_stable_even_and_not_tied_to_platform(env):
    ds = load_prepared(env.prepared)
    exp = ds.experiments[0]
    arms = [experiment_arm_for(pid, exp).condition for pid in range(400)]
    assert arms == [experiment_arm_for(pid, exp).condition for pid in range(400)]
    assert 0.4 < arms.count("cheap") / 400 < 0.6
    # The arm must not decide the platform (and so the model), or the effect would mix with the model difference.
    together = Counter((experiment_arm_for(pid, exp).condition, platform_for(pid, f"exp:{exp.id}"))
                       for pid in range(400))
    assert len(together) == 4 and min(together.values()) > 60


# --- Planning -----------------------------------------------------------------------------------------------------


def test_conditions_are_the_predictor_interface():
    assert set(CONDITIONS) == {"crowd", "faceless", "direct"}


def test_crowd_plan_counts_platforms_and_wave(env):
    from bench.twin2k.crowd import load_crowd
    ds = load_prepared(env.prepared)
    calls = plan_calls("crowd", ds, load_crowd(env.crowd), DEV, _setup())
    assert len(calls) == _expected_calls(DEV)
    assert len({c.key for c in calls}) == len(calls)
    assert {c.model_role for c in calls} == {"twitter", "reddit"}
    assert all(c.model_role == c.meta["platform"] for c in calls)
    pricing = [c for c in calls if c.meta["product_id"]]
    assert all(c.meta["product_id"] in DEV for c in pricing)
    # Prices come from the w1_3 cells, never from w4.
    w1_3 = {(c.product_id, c.price_index): c.price for c in ds.cells if c.wave == "w1_3"}
    for c in pricing:
        price = w1_3[(c.meta["product_id"], c.meta["price_index"])]
        assert c.meta["price"] == price
        shown = layout.FREE_PRICE if price == 0 else f"${price:.2f}"
        assert f"The product is priced at: {shown}." in _user_text(c.messages)
    slots = price_slots(load_crowd(env.crowd))
    for c in pricing:
        assert c.meta["price_index"] in price_indices(slots[c.meta["persona_id"]],
                                                      PRODUCTS.index(c.meta["product_id"]))
    # The persona's system message (OASIS's) is sent, with the interview text last.
    first = calls[0]
    assert [m["role"] for m in first.messages] == ["system", "system", "user"]
    assert _user_text(first.messages).startswith("You are being interviewed.")


def test_faceless_same_assignment_on_twitter_model_only(env):
    from bench.twin2k.crowd import load_crowd
    ds = load_prepared(env.prepared)
    crowd = load_crowd(env.crowd)
    faceless = plan_calls("faceless", ds, crowd, DEV, _setup())
    crowd_calls = plan_calls("crowd", ds, crowd, DEV, _setup())
    assert len(faceless) == len(crowd_calls)
    assert {c.model_role for c in faceless} == {"twitter"}
    assert faceless[0].messages[0]["content"] == "You are an adult living in the United States."
    cells = lambda cs: sorted(repr((c.meta["persona_id"], c.meta["product_id"], c.meta["price_index"],  # noqa: E731
                                    c.meta["experiment"], c.meta["arm"])) for c in cs)
    assert cells(faceless) == cells(crowd_calls)


def test_direct_on_both_models_when_they_differ(env):
    ds = load_prepared(env.prepared)
    same = plan_calls("direct", ds, [], DEV, _setup())
    assert len(same) == len(DEV) * 11 and {c.model_role for c in same} == {"twitter"}
    differ = _setup(reddit=_model("bigger-model"))
    both = plan_calls("direct", ds, [], DEV, differ)
    assert len(both) == 2 * len(DEV) * 11
    assert Counter(c.model_role for c in both) == {"twitter": len(DEV) * 11, "reddit": len(DEV) * 11}
    # Same model name on another host also differs.
    other_host = _setup(reddit=_model(base_url="http://other.invalid/v1"))
    assert len(plan_calls("direct", ds, [], DEV, other_host)) == 2 * len(DEV) * 11

    run_id, fake = _run(env, "direct", setups=[differ])
    lines = _lines(env, run_id)
    assert Counter(line["requested_model"] for line in lines) == {"small-model": 33, "bigger-model": 33}
    assert all(line["status"] == "ok" and line["answer"] == 35.0 for line in lines)
    assert all(line["persona_id"] is None and line["crowd_hash"] is None for line in lines)


@pytest.mark.parametrize("sealed", [False, True])
def test_planned_keys_match_plan_calls(env, sealed):
    """The report counts a sealed run's planned calls with planned_keys, without building the messages."""
    from bench.twin2k.crowd import load_crowd
    ds = load_prepared(env.prepared)
    if sealed:
        ds = replace(ds, experiments=[])
    crowd, products = load_crowd(env.crowd), SEALED if sealed else DEV
    for condition in ("crowd", "faceless"):
        assert planned_keys(condition, ds, crowd, products) == {
            c.key for c in plan_calls(condition, ds, crowd, products, _setup())}
    assert planned_keys("direct", ds, [], products) == {c.key for c in plan_calls("direct", ds, [], products,
                                                                                   _setup())}
    differ = _setup(reddit=_model("bigger-model"))
    assert planned_keys("direct", ds, [], products, direct_roles=("twitter", "reddit")) == {
        c.key for c in plan_calls("direct", ds, [], products, differ)}


def test_estimate_cost_chars_over_four_and_fixed_output():
    from bench.twin2k.runner import Call
    setup = _setup(twitter=_model(price_in=2.0, price_out=10.0))
    calls = [Call("k1", [{"role": "user", "content": "x" * 400}], "twitter", "crowd", {}),
             Call("k2", [{"role": "user", "content": "x" * 800}], "twitter", "direct", {})]
    expected = (100 + 200) * 2.0 / 1e6 + (100 + 300) * 10.0 / 1e6
    assert estimate_cost(calls, setup) == pytest.approx(expected)
    assert estimate_cost(calls, _setup(twitter=_model(price_in=None))) is None
    # Only the models the calls use matter.
    priced = _model(price_in=2.0, price_out=10.0)
    assert estimate_cost(calls, _setup(twitter=priced, reddit=_model("r", price_in=None))) == pytest.approx(expected)


# --- Running ------------------------------------------------------------------------------------------------------


def test_run_lines_have_every_field(env):
    run_id, fake = _run(env)
    lines = _lines(env, run_id)
    assert len(lines) == _expected_calls(DEV)
    fields = {"condition", "setup", "fingerprint", "crowd_hash", "prompt_hash", "persona_id", "product_id",
              "price_index", "experiment", "arm", "platform", "requested_model", "returned_model", "date", "answer",
              "raw", "status", "key", "sealed", "prompt_tokens", "completion_tokens"}
    for line in lines:
        assert fields <= set(line)
        assert line["crowd_hash"] == "aaaa1111" and line["condition"] == "crowd" and line["sealed"] is False
    pricing = [x for x in lines if x["product_id"]]
    assert {x["answer"] for x in pricing} == {layout.YES_LABEL}
    numeric = [x for x in lines if x["experiment"] == "anchoring_redwood"]
    assert len(numeric) == N_PERSONAS and {x["answer"] for x in numeric} == {1000.0}
    choice = [x for x in lines if x["experiment"] == "absolute_relative"]
    assert {x["answer"] for x in choice} == {"Yes"}
    assert lines[0]["prompt_tokens"] == 11 and lines[0]["completion_tokens"] == 7


def test_client_gets_no_sampling_settings(env):
    _, fake = _run(env)
    assert fake.requests
    assert all(set(kwargs) == {"model", "messages"} for _, kwargs in fake.requests)


def test_one_client_per_model_closed_at_the_end(env):
    _, fake = _run(env, "direct", setups=[_setup(reddit=_model("bigger-model"))])
    assert sorted(m.model for m in fake.models) == ["bigger-model", "small-model"]
    assert fake.closed == 2


def test_unparsed_reply_is_unreadable(env):
    fake = FakeLLM(reply=lambda m: "Hmm, hard to say.")
    run_id, _ = _run(env, fake=fake)
    lines = _lines(env, run_id)
    assert {x["status"] for x in lines} == {"unreadable"}
    assert all(x["answer"] is None and x["raw"] == "Hmm, hard to say." for x in lines)


def test_records_returned_model_name(env):
    run_id, _ = _run(env, fake=FakeLLM(returned_model="small-model-2512"))
    lines = _lines(env, run_id)
    assert {x["requested_model"] for x in lines} == {"small-model"}
    assert {x["returned_model"] for x in lines} == {"small-model-2512"}


def test_failed_call_written_as_error_and_run_continues(env):
    def reply(messages):
        if "Product loop02" in _user_text(messages):
            return RuntimeError("429 rate limited")
        return default_reply(messages)

    run_id, _ = _run(env, fake=FakeLLM(reply))
    lines = _lines(env, run_id)
    assert len(lines) == _expected_calls(DEV)
    errors = [x for x in lines if x["status"] == "error"]
    assert errors and all(x["product_id"] == "loop02" for x in errors)
    assert "429 rate limited" in errors[0]["error"]
    assert all(x["status"] == "ok" for x in lines if x["product_id"] != "loop02")


def test_malformed_reply_written_as_error_and_run_continues(env):
    class Malformed(FakeLLM):
        def __call__(self, model):
            client = super().__call__(model)
            create = client.chat.completions.create

            async def maybe_empty(**kwargs):
                response = await create(**kwargs)
                if "Product loop02 at $0 (" in _user_text(kwargs["messages"]):
                    response.choices = []  # e.g. a content filter
                return response

            client.chat.completions.create = maybe_empty
            return client

    run_id, fake = _run(env, "direct", fake=Malformed())
    lines = _lines(env, run_id)
    assert len(lines) == len(DEV) * 11 == len(fake.requests)
    errors = [x for x in lines if x["status"] == "error"]
    assert [(x["product_id"], x["price_index"]) for x in errors] == [("loop02", 0)]
    assert errors[0]["error"].startswith("IndexError")
    assert all(x["status"] == "ok" for x in lines if x is not errors[0])


def test_resume_skips_done_and_retries_errors(env, capsys):
    def flaky(messages):
        text = _user_text(messages)
        if "Product loop02" in text:
            return RuntimeError("timeout")
        if "Product loop04" in text:
            return "Not sure."  # unreadable: done, never retried
        return default_reply(messages)

    first, _ = _run(env, fake=FakeLLM(flaky))
    first_lines = _lines(env, first)
    errors = {x["key"] for x in first_lines if x["status"] == "error"}
    assert errors and any(x["status"] == "unreadable" for x in first_lines)

    second, fake = _run(env)
    assert second != first
    assert len(fake.requests) == len(errors)
    assert {x["key"] for x in _lines(env, second)} == errors

    third, fake = _run(env)
    assert fake.requests == [] and _lines(env, third) == []
    assert "nothing to run" in capsys.readouterr().out.lower()


def test_resume_is_per_setup_fingerprint(env):
    _run(env)
    _, fake = _run(env, setups=[_setup(twitter=_model("another-model"))])
    assert len(fake.requests) == _expected_calls(DEV)


def test_resume_ignores_other_crowd(env):
    _run(env)
    other = _write_crowd(env.tmp / "crowds2", "bbbb2222")
    run_id, fake = _run(env, crowd=other)
    assert len(fake.requests) == _expected_calls(DEV)
    assert {x["crowd_hash"] for x in _lines(env, run_id)} == {"bbbb2222"}


def test_resume_ignores_other_prompt_hash(env, monkeypatch):
    _run(env, "direct")
    monkeypatch.setattr("bench.twin2k.runner.prompt_hash", lambda: "f" * 64)
    _, fake = _run(env, "direct")
    assert len(fake.requests) == len(DEV) * 11


def test_crowd_built_with_other_prompts_is_refused(env, monkeypatch):
    fake = FakeLLM()
    monkeypatch.setattr("bench.twin2k.runner.prompt_hash", lambda: "f" * 64)
    with pytest.raises(RunRefused, match="rebuild the crowd"):
        _run(env, fake=fake)  # the crowd's meta holds the old prompt hash
    rebuilt = _write_crowd(env.tmp / "crowds2", "bbbb2222", p_hash="f" * 64)
    _, fake2 = _run(env, crowd=rebuilt)
    assert fake.requests == [] and len(fake2.requests) == _expected_calls(DEV)


def test_crowd_without_a_prompt_hash_is_refused(env):
    meta_path = env.crowd.with_name("personas-aaaa1111.meta.json")
    meta = json.loads(meta_path.read_text())
    del meta["prompt_hash"]
    meta_path.write_text(json.dumps(meta))
    fake = FakeLLM()
    with pytest.raises(RunRefused, match="rebuild the crowd"):
        _run(env, "faceless", fake=fake)
    assert fake.requests == []


def test_dev_run_never_touches_sealed_products(env):
    run_id, fake = _run(env)
    lines = _lines(env, run_id)
    assert {x["product_id"] for x in lines if x["product_id"]} == set(DEV)
    for _, kwargs in fake.requests:
        assert "Product loop03" not in _user_text(kwargs["messages"])
    run_id, fake = _run(env, "direct")
    assert {x["product_id"] for x in _lines(env, run_id)} == set(DEV)


def test_sealed_requires_flag_and_runs_once(env):
    run_id, fake = _run(env, sealed=True)
    lines = _lines(env, run_id)
    # Only sealed products, and no experiments (they are development-only).
    assert {x["product_id"] for x in lines} == set(SEALED)
    assert len(lines) == N_PERSONAS * len(SEALED) * 3
    assert all(x["sealed"] is True and x["experiment"] is None for x in lines)

    with pytest.raises(RunRefused, match="sealed"):
        _run(env, sealed=True, fake=(again := FakeLLM()))
    assert again.requests == []
    # Not even with another crowd: the rule is per (condition, fingerprint, prompt hash).
    other = _write_crowd(env.tmp / "crowds2", "bbbb2222")
    with pytest.raises(RunRefused):
        _run(env, sealed=True, crowd=other)
    # Another condition or another setup may still have its first sealed run.
    _run(env, "direct", sealed=True)
    _run(env, sealed=True, setups=[_setup(twitter=_model("another-model"))])
    # Development runs stay allowed after a sealed run.
    _run(env)


def _failing_on(product):
    def reply(messages):
        return RuntimeError("timeout") if f"Product {product}" in _user_text(messages) else default_reply(messages)
    return reply


def test_sealed_run_can_be_resumed_and_retries_only_its_errors(env):
    first, _ = _run(env, sealed=True, fake=FakeLLM(_failing_on("loop03")))
    errors = {x["key"] for x in _lines(env, first) if x["status"] == "error"}
    assert errors and len(errors) == N_PERSONAS * 3
    again, fake = _run(env, sealed=True, resume=first)
    assert again == first
    assert len(fake.requests) == len(errors)
    lines = _lines(env, first)  # the same run file, with the retries appended
    assert len(lines) == 2 * len(errors)
    assert {x["key"] for x in lines[len(errors):]} == errors
    assert all(x["status"] == "ok" and x["run_id"] == first for x in lines[len(errors):])
    assert len(list(env.runs.glob("*.jsonl"))) == 1
    # Once complete, resuming makes no calls.
    _, fake = _run(env, sealed=True, resume=first)
    assert fake.requests == []


def test_new_sealed_run_still_refused_after_resume_exists(env):
    first, _ = _run(env, sealed=True, fake=FakeLLM(_failing_on("loop03")))
    fake = FakeLLM()
    with pytest.raises(RunRefused, match="sealed"):
        _run(env, sealed=True, fake=fake)
    assert fake.requests == []
    # Resuming another run ID (a development run) as the sealed run is refused too.
    dev_run, _ = _run(env)
    with pytest.raises(RunRefused):
        _run(env, sealed=True, resume=dev_run, fake=fake)
    with pytest.raises(RunRefused):
        _run(env, sealed=True, resume="20990101T000000Z-crowd-sealed", fake=fake)
    # A sealed run of another condition can't be resumed under this one.
    direct_sealed, _ = _run(env, "direct", sealed=True)
    with pytest.raises(RunRefused):
        _run(env, sealed=True, resume=direct_sealed, fake=fake)
    assert fake.requests == []


def test_resume_with_another_crowd_is_refused(env):
    first, _ = _run(env, sealed=True, fake=FakeLLM(_failing_on("loop03")))
    other = _write_crowd(env.tmp / "crowds2", "bbbb2222")
    fake = FakeLLM()
    with pytest.raises(RunRefused, match="crowd_hash"):
        _run(env, sealed=True, resume=first, crowd=other, fake=fake)
    assert fake.requests == []


def test_resume_with_another_prompt_hash_is_refused(env, monkeypatch):
    # direct: a crowd condition would be stopped earlier, by its crowd's prompt hash.
    first, _ = _run(env, "direct", sealed=True, fake=FakeLLM(_failing_on("loop03")))
    monkeypatch.setattr("bench.twin2k.runner.prompt_hash", lambda: "f" * 64)
    fake = FakeLLM()
    with pytest.raises(RunRefused, match="prompt_hash"):
        _run(env, "direct", sealed=True, resume=first, fake=fake)
    assert fake.requests == []


def test_resume_with_other_models_is_refused(env):
    first, _ = _run(env, sealed=True, fake=FakeLLM(_failing_on("loop03")))
    fake = FakeLLM()
    with pytest.raises(RunRefused, match="fingerprint"):
        _run(env, sealed=True, resume=first, setups=[_setup(twitter=_model("another-model"))], fake=fake)
    assert fake.requests == []


def test_resume_plans_error_and_missing_keys_of_the_run(env):
    first, _ = _run(env, fake=FakeLLM(_failing_on("loop02")))
    path = env.runs / f"{first}.jsonl"
    lines = path.read_text().splitlines()
    # Keep a few error lines and a few answered ones; drop the rest, as if the run had been killed early (calls still
    # pending then have no line at all).
    errors = [x for x in lines if json.loads(x)["status"] == "error"][:3]
    answered = [x for x in lines if json.loads(x)["status"] == "ok"][:2]
    path.write_text("\n".join(errors + answered) + "\n")
    again, fake = _run(env, resume=first)
    assert again == first
    from bench.twin2k.crowd import load_crowd
    planned = {c.key for c in plan_calls("crowd", load_prepared(env.prepared), load_crowd(env.crowd), DEV,
                                         _setup())}
    called = {x["key"] for x in _lines(env, first)[5:]}
    assert called == planned - {json.loads(x)["key"] for x in answered}
    assert len(fake.requests) == _expected_calls(DEV) - 2


def test_interrupted_sealed_run_can_be_finished_with_resume(env, capsys):
    first, _ = _run(env, sealed=True)
    path = env.runs / f"{first}.jsonl"
    lines = path.read_text().splitlines()
    path.write_text("\n".join(lines[:5]) + "\n")  # killed after 5 answers: no error lines, just missing ones
    with pytest.raises(RunRefused, match="sealed"):
        _run(env, sealed=True)
    again, fake = _run(env, sealed=True, resume=first)
    assert again == first
    assert len(fake.requests) == len(lines) - 5
    assert {x["key"] for x in _lines(env, first)} == {json.loads(x)["key"] for x in lines}
    _, fake = _run(env, sealed=True, resume=first)
    assert fake.requests == []
    assert "nothing to run" in capsys.readouterr().out.lower()


def test_resume_never_adds_keys_outside_the_runs_plan(env, capsys):
    first, _ = _run(env, sealed=True, fake=FakeLLM(_failing_on("loop03")))
    path = env.runs / f"{first}.jsonl"
    lines = [json.loads(x) for x in path.read_text().splitlines()]
    # An error line whose key the run never planned (a persona outside the crowd, a development product).
    stray = {**lines[0], "key": "99:loop01:0:twitter", "persona_id": 99, "product_id": "loop01"}
    path.write_text("".join(json.dumps(x) + "\n" for x in [*lines[:2], stray]))
    from bench.twin2k.crowd import load_crowd
    ds = load_prepared(env.prepared)
    plan = {c.key for c in plan_calls("crowd", replace(ds, experiments=[]), load_crowd(env.crowd), SEALED,
                                      _setup())}
    other = _setup(twitter=_model("another-model"), name="other")  # given, but not part of the resumed run
    _, fake = _run(env, sealed=True, resume=first, setups=[_setup(), other])
    assert f"crowd on other: not part of run {first}, nothing to run" in capsys.readouterr().out
    called = _lines(env, first)[3:]
    # Both kept lines are errors (every sealed call failed), so the whole plan is asked again, and nothing else.
    assert {x["key"] for x in called} == plan and len(called) == len(plan) == len(fake.requests)
    assert all(x["product_id"] in SEALED and x["experiment"] is None for x in called)
    assert all(m.model != "another-model" for m, _ in fake.requests)
    assert "99:loop01:0:twitter" not in {x["key"] for x in called}


def test_resume_counts_the_last_line_per_key(env):
    first, _ = _run(env, fake=FakeLLM(_failing_on("loop02")))
    _run(env, resume=first, fake=FakeLLM(_failing_on("loop02")))  # the retries fail again
    _, fake = _run(env, resume=first)
    assert len(fake.requests) == N_PERSONAS * 3  # each loop02 key once, though it has two error lines


@pytest.mark.parametrize("bad", ["../x", "a/b", "..", "runs/../../etc", "a\\b", ""])
def test_resume_id_must_be_a_plain_name(env, bad):
    with pytest.raises(RunRefused, match="run ID"):
        _run(env, resume=bad)


def test_development_run_can_be_resumed_into_its_own_file(env):
    first, _ = _run(env, fake=FakeLLM(_failing_on("loop02")))
    again, fake = _run(env, resume=first)
    assert again == first and len(list(env.runs.glob("*.jsonl"))) == 1
    with pytest.raises(RunRefused):
        _run(env, sealed=True, resume=first)


@pytest.mark.parametrize("setups", [
    lambda: [_setup(), _setup()],  # same name
    lambda: [_setup(name="a"), _setup(name="b")],  # same models under two names
])
def test_duplicate_setups_refused_before_planning(env, setups, monkeypatch):
    planned = []
    monkeypatch.setattr("bench.twin2k.runner.plan_calls", lambda *a, **k: planned.append(a) or [])
    fake = FakeLLM()
    with pytest.raises(RunRefused, match="twice"):
        _run(env, setups=setups(), fake=fake)
    assert planned == [] and fake.requests == []


def test_sealed_refusal_checks_every_setup_before_any_call(env):
    _run(env, sealed=True)
    fake = FakeLLM()
    with pytest.raises(RunRefused):
        _run(env, sealed=True, setups=[_setup(twitter=_model("another-model")), _setup()], fake=fake)
    assert fake.requests == []


def test_cost_stop_without_yes(env, capsys):
    pricey = _setup(twitter=_model(price_in=1e6, price_out=1e6))
    fake = FakeLLM()
    with pytest.raises(RunRefused, match="--yes"):
        _run(env, setups=[pricey], max_cost=10.0, yes=False, fake=fake)
    assert fake.requests == []
    assert not (env.runs.exists() and list(env.runs.glob("*.jsonl")))
    out = capsys.readouterr().out
    assert str(_expected_calls(DEV)) in out and "€" in out
    # Under the cap it runs without --yes; with --yes it runs whatever the estimate.
    _, fake = _run(env, max_cost=10.0, yes=False)
    assert len(fake.requests) == _expected_calls(DEV)
    _, fake = _run(env, "direct", setups=[pricey], max_cost=10.0, yes=True)
    assert len(fake.requests) == len(DEV) * 11


def test_unknown_price_needs_yes(env, capsys):
    free_of_prices = _setup(twitter=_model(price_in=None, price_out=None))
    fake = FakeLLM()
    with pytest.raises(RunRefused, match="--yes"):
        _run(env, setups=[free_of_prices], max_cost=1e12, yes=False, fake=fake)
    assert fake.requests == []
    assert "unknown" in capsys.readouterr().out.lower()
    _, fake = _run(env, setups=[free_of_prices], max_cost=0.0, yes=True)
    assert len(fake.requests) == _expected_calls(DEV)


def test_concurrency_is_capped_per_setup(env):
    state = {"now": 0, "peak": 0}

    class Slow(FakeLLM):
        def __call__(self, model):
            async def create(**kwargs):
                state["now"] += 1
                state["peak"] = max(state["peak"], state["now"])
                await asyncio.sleep(0.001)
                state["now"] -= 1
                self.requests.append((model, kwargs))
                return SimpleNamespace(model=kwargs["model"],
                                       choices=[SimpleNamespace(message=SimpleNamespace(content="35"))], usage=None)
            return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))

    slow = Slow()
    run_id, _ = _run(env, "direct", fake=slow)
    assert state["peak"] == 2  # _setup() has concurrency 2
    assert _lines(env, run_id)[0]["prompt_tokens"] is None


def test_summary_counts_per_condition(env, capsys):
    def reply(messages):
        return "Not sure." if "Product loop02" in _user_text(messages) else default_reply(messages)

    _run(env, fake=FakeLLM(reply))
    out = capsys.readouterr().out
    assert "crowd" in out and "ok" in out and "unreadable" in out and "error" in out


def test_read_lines_skips_a_torn_last_line(env):
    run_id, _ = _run(env, "direct")
    path = env.runs / f"{run_id}.jsonl"
    with open(path, "a") as fh:
        fh.write('{"condition": "dir')  # a crash mid-write
    assert len(read_lines(env.runs)) == len(DEV) * 11


def test_crowd_condition_needs_a_crowd(env):
    with pytest.raises(RunRefused, match="crowd"):
        asyncio.run(run("crowd", [_setup()], False, 10.0, True, env.runs, FakeLLM(), prepared_dir=env.prepared,
                        crowd_path=None, sealed_path=env.sealed))


# --- Command line -------------------------------------------------------------------------------------------------


def test_run_subcommand_options():
    args = build_parser().parse_args(["run", "--condition", "crowd", "--setup", "a", "--setup", "b", "--sealed",
                                      "--max-cost", "3.5", "--yes"])
    assert (args.condition, args.setup, args.sealed, args.max_cost, args.yes) == ("crowd", ["a", "b"], True, 3.5,
                                                                                   True)
    args = build_parser().parse_args(["run", "--condition", "direct"])
    assert (args.setup, args.sealed, args.max_cost, args.yes, args.crowd, args.resume) == (
        None, False, 10.0, False, None, None)
    args = build_parser().parse_args(["run", "--condition", "crowd", "--sealed", "--resume", "20261217T000000Z-x"])
    assert args.resume == "20261217T000000Z-x"
    with pytest.raises(SystemExit):
        build_parser().parse_args(["run", "--condition", "twins"])


def test_default_crowd_needs_exactly_one_file(tmp_path):
    with pytest.raises(SystemExit, match="no crowd"):
        default_crowd(tmp_path)
    only = _write_crowd(tmp_path, "aaaa1111")
    (tmp_path / "personas-cccc.jsonl.tmp").write_text("")
    assert default_crowd(tmp_path) == only
    _write_crowd(tmp_path, "bbbb2222")
    with pytest.raises(SystemExit, match="--crowd"):
        default_crowd(tmp_path)


def _cli(monkeypatch, env, setups: str | None):
    from bench.twin2k import __main__ as cli
    path = env.tmp / "setups.json"
    if setups is not None:
        path.write_text(setups)
    monkeypatch.setattr(cli, "SETUPS_PATH", path)
    monkeypatch.setattr(cli, "SEALED_PATH", env.sealed)
    return cli


@pytest.mark.parametrize("setups, message", [
    (None, "Unknown setup 'nope'"),  # no setups.json
    ('{"other": {}}', "Unknown setup 'nope'"),
    ("{not json", "Expecting property name"),  # a JSONDecodeError is a ValueError
])
def test_cli_prints_setup_errors_without_a_traceback(env, monkeypatch, capsys, setups, message):
    cli = _cli(monkeypatch, env, setups)
    for argv in (["run", "--condition", "direct", "--setup", "nope"], ["personas", "--setup", "nope"]):
        assert cli.main(argv) == 1
        err = capsys.readouterr().err
        assert err.startswith("Stopped: ") and message in err and "Traceback" not in err


def test_cli_prints_a_missing_api_key_without_a_traceback(env, monkeypatch, capsys):
    model = {"base_url": "http://fake.invalid/v1", "model": "m", "key_env": "BENCH_TEST_KEY_NOT_SET",
             "price_in": 0, "price_out": 0}
    cli = _cli(monkeypatch, env, json.dumps({"fake": {"persona": model, "twitter": model, "reddit": model}}))
    monkeypatch.delenv("BENCH_TEST_KEY_NOT_SET", raising=False)
    assert cli.main(["run", "--condition", "direct", "--setup", "fake", "--prepared-dir", str(env.prepared),
                     "--run-dir", str(env.runs)]) == 1
    assert "Stopped: API key not set: export BENCH_TEST_KEY_NOT_SET" in capsys.readouterr().err
    assert not (env.runs.exists() and list(env.runs.glob("*.jsonl")))

    from bench.twin2k.crowd import CrowdServices
    from bench.twin2k.setups import api_key

    def make_ontology(setup, brief):
        api_key(setup.persona)  # as the real services do before their first call

    monkeypatch.setattr(cli, "CROWD_DIR", env.tmp / "crowd-out")
    monkeypatch.setattr(cli, "crowd_services", lambda: CrowdServices(make_ontology, None, None, None))
    assert cli.main(["personas", "--setup", "fake", "--n", "6"]) == 1
    assert "Stopped: API key not set: export BENCH_TEST_KEY_NOT_SET" in capsys.readouterr().err
