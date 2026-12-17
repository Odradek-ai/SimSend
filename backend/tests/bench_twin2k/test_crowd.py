import json
from dataclasses import dataclass

import pytest

from bench.twin2k.crowd import CrowdServices, build_crowd, crowd_hash, load_crowd
from bench.twin2k.setups import Model, Setup

M = Model("https://x/v1", "m1", "KEY", None, None)
SETUP = Setup("t", M, M, M, concurrency=4)


@dataclass
class FakeEntity:
    uuid: str
    name: str
    etype: str
    summary: str = ""

    @property
    def labels(self):
        return ["Entity", self.etype]

    def get_entity_type(self):
        return self.etype


class FakeProfile:
    def __init__(self, uid, name):
        self.uid, self.name = uid, name

    def to_reddit_format(self):
        return {
            "user_id": self.uid, "username": self.name, "name": self.name, "bio": "b",
            "persona": "p", "age": 20 + self.uid % 50, "gender": "female" if self.uid % 2 else "male",
            "country": "US",
        }


class FakeGen:
    fallback_ids = set()
    fail_ids = set()
    calls = 0

    def __init__(self, kinds):
        self.kinds = kinds

    def _generate_profile_rule_based(self, *a, **kw):
        return None

    def _is_individual_entity(self, t):
        return self.kinds.get(t.lower()) == "individual"

    def generate_profile_from_entity(self, entity, user_id, use_llm=True):
        type(self).calls += 1
        if user_id in self.fail_ids:
            raise ValueError("boom")
        if user_id in self.fallback_ids:
            self._generate_profile_rule_based(entity)
        return FakeProfile(user_id, entity.name)


def make_services(n_ind=6, n_org=2):
    calls = []
    types = [{"name": f"Shopper{i}", "kind": "individual"} for i in range(n_ind)]
    types += [{"name": f"Brand{i}", "kind": "organization"} for i in range(n_org)]
    ontology = {"entity_types": types}
    entities = [FakeEntity(f"u{i}", f"E{i}", f"Shopper{i}") for i in range(n_ind)]
    entities += [FakeEntity(f"o{i}", f"B{i}", f"Brand{i}") for i in range(n_org)]

    def gen_ontology(setup, brief):
        calls.append("ontology")
        return ontology

    def gen_graph(brief, ont):
        calls.append("graph")
        return "g1"

    def read_entities(graph_id):
        calls.append("entities")
        return entities

    def make_gen(setup, graph_id, ont):
        calls.append("generator")
        return FakeGen({t["name"].lower(): t["kind"] for t in ont["entity_types"]})

    return CrowdServices(gen_ontology, gen_graph, read_entities, make_gen), calls


@pytest.fixture(autouse=True)
def reset_fake():
    FakeGen.fallback_ids, FakeGen.fail_ids, FakeGen.calls = set(), set(), 0
    yield
    FakeGen.fallback_ids, FakeGen.fail_ids, FakeGen.calls = set(), set(), 0


@pytest.fixture
def brief(tmp_path):
    p = tmp_path / "brief.md"
    p.write_text("a shop")
    return p


def build(tmp_path, brief, services, n=300, setup=SETUP):
    return build_crowd(setup, n=n, brief_path=brief, out_dir=tmp_path / "out", services=services)


def meta_of(path):
    return json.loads(path.with_suffix("").with_suffix(".meta.json").read_text())


def test_keeps_only_individual_entities(tmp_path, brief):
    svc, _ = make_services()
    path = build(tmp_path, brief, svc, n=12)
    meta = meta_of(path)
    assert len(meta["entities_kept"]) == 6
    assert sorted(e["name"] for e in meta["entities_dropped"]) == ["B0", "B1"]
    assert meta["entities_dropped"][0]["kind"] == "organization"
    assert meta["entities_kept"][0]["type"].startswith("Shopper")


def test_stops_below_five_consumer_entities(tmp_path, brief):
    svc, _ = make_services(n_ind=4)
    with pytest.raises(RuntimeError, match="4"):
        build(tmp_path, brief, svc)


def test_round_robin_reaches_n_evenly(tmp_path, brief):
    svc, _ = make_services()
    rows = load_crowd(build(tmp_path, brief, svc, n=300))
    assert [r["persona_id"] for r in rows] == list(range(300))
    counts = {}
    for r in rows:
        counts[r["entity_uuid"]] = counts.get(r["entity_uuid"], 0) + 1
    assert set(counts.values()) == {50} and len(counts) == 6
    assert rows[0]["profile"]["username"] == "E0"


def test_existing_crowd_is_reused(tmp_path, brief):
    svc, calls = make_services()
    p1 = build(tmp_path, brief, svc, n=12)
    n_calls = len(calls)
    p2 = build(tmp_path, brief, svc, n=12)
    assert p1 == p2 and len(calls) == n_calls


def test_hash_changes_with_brief_model_n_or_prompts():
    base = crowd_hash("a", SETUP, 300, "ph1")
    assert len(base) == 16
    assert crowd_hash("b", SETUP, 300, "ph1") != base
    assert crowd_hash("a", SETUP, 301, "ph1") != base
    other = Setup("t", Model("https://x/v1", "m2", "KEY", None, None), M, M)
    assert crowd_hash("a", other, 300, "ph1") != base
    assert crowd_hash("a", SETUP, 300, "ph2") != base
    assert crowd_hash("a", Setup("zzz", M, M, M, 1), 300, "ph1") == base


def test_meta_records_the_prompt_hash_and_a_prompt_change_builds_a_new_crowd(tmp_path, brief, monkeypatch):
    from bench.twin2k.prompts import prompt_hash

    svc, calls = make_services()
    first = build(tmp_path, brief, svc, n=12)
    assert meta_of(first)["prompt_hash"] == prompt_hash()
    n_calls = len(calls)
    monkeypatch.setattr("bench.twin2k.crowd.prompt_hash", lambda: "f" * 64)
    second = build(tmp_path, brief, svc, n=12)
    assert second != first and len(calls) > n_calls  # not reused: the persona prompts changed
    assert meta_of(second)["prompt_hash"] == "f" * 64
    assert meta_of(second)["hash"] in second.name


def test_meta_has_demographic_counts(tmp_path, brief):
    svc, _ = make_services()
    meta = meta_of(build(tmp_path, brief, svc, n=12))
    assert meta["rule_based_fallbacks"] == 0
    assert meta["graph_id"] == "g1" and meta["ontology"]["entity_types"]
    assert meta["gender"] == {"male": 6, "female": 6}
    assert meta["country"] == {"US": 12}
    assert sum(meta["age_band"].values()) == 12
    assert meta["date"]


def test_counts_rule_based_fallbacks_in_meta(tmp_path, brief):
    svc, _ = make_services()
    FakeGen.fallback_ids = {3, 40}
    assert meta_of(build(tmp_path, brief, svc, n=300))["rule_based_fallbacks"] == 2


def test_refuses_to_freeze_when_too_many_fallbacks(tmp_path, brief):
    svc, _ = make_services()
    FakeGen.fallback_ids = {1, 2, 3}  # 3 of 100 > 2%
    with pytest.raises(RuntimeError, match="rule-based"):
        build(tmp_path, brief, svc, n=100)
    assert list((tmp_path / "out").glob("personas-*")) == []


def test_worker_failure_cancels_pending_calls(tmp_path, brief):
    svc, _ = make_services()
    FakeGen.fail_ids = {0}
    with pytest.raises(ValueError):
        build(tmp_path, brief, svc, n=300)
    assert FakeGen.calls < 30
    assert list((tmp_path / "out").glob("personas-*")) == []
