"""Consumer types the ontology invents must get consumer personas, not brand-account ones.

The ontology names its own entity types per brief (its prompt suggests
"HealthConsciousConsumer", "BeautyInfluencer", ...). The persona maker used to
decide "person or brand" from a fixed list of type names only, so any invented
consumer type got the brand-account prompt (age 30, gender "other").
"""

import pytest

from app.models.project import ProjectManager
from app.services import simulation_manager as sm_module
from app.services.oasis_profile_generator import (
    OasisProfileGenerator,
    entity_kinds_from_ontology,
)
from app.services.ontology_generator import OntologyGenerator
from app.services.simulation_manager import SimulationManager, SimulationStatus
from app.services.zep_entity_reader import EntityNode, FilteredEntities


ONTOLOGY = {
    "entity_types": [
        {"name": "HealthConsciousConsumer", "kind": "individual"},
        {"name": "GroceryChain", "kind": "organization"},
        {"name": "FoodBlogger"},  # the model left kind out
        {"name": "Person", "kind": "individual"},
        {"name": "Organization", "kind": "organization"},
    ],
    "edge_types": [],
}


# ------------------------------------------------------------ persona maker

def test_invented_consumer_type_is_individual_when_ontology_says_so():
    gen = OasisProfileGenerator(entity_kinds=entity_kinds_from_ontology(ONTOLOGY))
    assert gen._is_individual_entity("HealthConsciousConsumer")
    assert not gen._is_individual_entity("GroceryChain")


def test_kind_lookup_ignores_case():
    gen = OasisProfileGenerator(entity_kinds={"HealthConsciousConsumer": "individual"})
    assert gen._is_individual_entity("healthconsciousconsumer")


def test_ontology_kind_overrides_fixed_list():
    gen = OasisProfileGenerator(entity_kinds={"Company": "individual"})
    assert gen._is_individual_entity("Company")


def test_types_without_kind_fall_back_to_fixed_list():
    gen = OasisProfileGenerator(entity_kinds=entity_kinds_from_ontology(ONTOLOGY))
    assert gen._is_individual_entity("PriceSensitiveShopper")
    assert not gen._is_individual_entity("FoodBlogger")
    assert not OasisProfileGenerator()._is_individual_entity("HealthConsciousConsumer")


def test_kinds_from_ontology_skips_missing_and_invalid():
    onto = {"entity_types": [
        {"name": "A", "kind": "individual"},
        {"name": "B", "kind": "Organization "},
        {"name": "C"},
        {"name": "D", "kind": "robot"},
        {"kind": "individual"},
    ]}
    assert entity_kinds_from_ontology(onto) == {"A": "individual", "B": "organization"}
    assert entity_kinds_from_ontology(None) == {}
    assert entity_kinds_from_ontology({}) == {}


def test_invented_consumer_gets_consumer_prompt(monkeypatch):
    gen = OasisProfileGenerator(entity_kinds={"HealthConsciousConsumer": "individual"})
    seen = {}

    def fake_individual(*args, **kwargs):
        seen["prompt"] = "individual"
        return "p"

    def fake_group(*args, **kwargs):
        seen["prompt"] = "group"
        return "p"

    class FakeCompletions:
        def create(self, **kwargs):
            raise RuntimeError("stop after prompt choice")

    class FakeClient:
        class chat:
            completions = FakeCompletions()

    monkeypatch.setattr(gen, "_build_individual_persona_prompt", fake_individual)
    monkeypatch.setattr(gen, "_build_group_persona_prompt", fake_group)
    monkeypatch.setattr(gen, "client", FakeClient())

    gen._generate_profile_with_llm("Dana", "HealthConsciousConsumer", "", {}, "")
    assert seen["prompt"] == "individual"


# ------------------------------------------------------------------ ontology

def _ontology_generator():
    return OntologyGenerator(llm_client=object())


def test_validation_keeps_valid_kinds_and_drops_invalid():
    result = _ontology_generator()._validate_and_process({
        "entity_types": [
            {"name": "HealthConsciousConsumer", "kind": "individual"},
            {"name": "GroceryChain", "kind": " Organization"},
            {"name": "FoodBlogger", "kind": "blogger"},
        ],
        "edge_types": [],
    })
    kinds = {e["name"]: e.get("kind") for e in result["entity_types"]}
    assert kinds["HealthConsciousConsumer"] == "individual"
    assert kinds["GroceryChain"] == "organization"
    assert "kind" not in next(e for e in result["entity_types"] if e["name"] == "FoodBlogger")


def test_validation_gives_fallback_types_their_kind():
    result = _ontology_generator()._validate_and_process({"entity_types": [], "edge_types": []})
    kinds = {e["name"]: e.get("kind") for e in result["entity_types"]}
    assert kinds == {"Person": "individual", "Organization": "organization"}


def test_validation_fills_kind_on_fallbacks_the_model_wrote():
    result = _ontology_generator()._validate_and_process({
        "entity_types": [{"name": "Person"}, {"name": "Organization"}],
        "edge_types": [],
    })
    kinds = {e["name"]: e.get("kind") for e in result["entity_types"]}
    assert kinds == {"Person": "individual", "Organization": "organization"}


# ------------------------------------------------------------- preparation

def test_prepare_passes_project_ontology_kinds_to_persona_maker(data_dirs, monkeypatch):
    monkeypatch.setattr(SimulationManager, "_cache", {})
    project = ProjectManager.create_project(name="kinds")
    project.ontology = ONTOLOGY
    ProjectManager.save_project(project)

    mgr = SimulationManager()
    state = mgr.create_simulation(project_id=project.project_id, graph_id="g1")

    entity = EntityNode(uuid="u1", name="Dana", labels=["Entity", "HealthConsciousConsumer"],
                        summary="", attributes={})

    class FakeReader:
        def filter_defined_entities(self, **kwargs):
            return FilteredEntities(entities=[entity], entity_types={"HealthConsciousConsumer"},
                                    total_count=1, filtered_count=1)

    captured = {}

    class FakeGenerator:
        def __init__(self, **kwargs):
            captured.update(kwargs)

        def generate_profiles_from_entities(self, **kwargs):
            raise RuntimeError("stop after construction")

    monkeypatch.setattr(sm_module, "ZepEntityReader", FakeReader)
    monkeypatch.setattr(sm_module, "OasisProfileGenerator", FakeGenerator)

    with pytest.raises(RuntimeError, match="stop after construction"):
        mgr.prepare_simulation(state.simulation_id, "req", "doc")

    assert mgr.get_simulation(state.simulation_id).status == SimulationStatus.FAILED
    assert captured["entity_kinds"] == {
        "HealthConsciousConsumer": "individual",
        "GroceryChain": "organization",
        "Person": "individual",
        "Organization": "organization",
    }
