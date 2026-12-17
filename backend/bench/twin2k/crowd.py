"""The frozen crowd: personas made by SimSend's own persona maker, once.

Runs SimSend's steps on a fixed brief (ontology, Zep graph, entities), keeps the
entities the product treats as individuals, and generates N personas spread
evenly over them. The result is frozen to a JSONL file named by a hash of the
brief, the persona model, N and the prompt hash (which covers the persona
prompts), so later runs never need Zep, and a prompt change gets a new crowd.
"""

import hashlib
import json
import os
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from .prompts import prompt_hash
from .setups import MissingKey, Setup, api_key

HERE = Path(__file__).resolve().parent
DEFAULT_BRIEF = HERE / "brief.md"
DEFAULT_OUT = HERE.parent / "data" / "twin2k"
MIN_ENTITIES = 5
MAX_FALLBACK_SHARE = 0.02
SIMULATION_REQUIREMENT = (
    "Predict how different kinds of US shoppers would react to the prices this shop sets "
    "for everyday groceries and household goods."
)


@dataclass
class CrowdServices:
    """Factories for the SimSend services, so tests can inject fakes."""

    make_ontology: Callable[[Setup, str], Dict[str, Any]]  # (setup, brief) -> ontology
    make_graph: Callable[[str, Dict[str, Any]], str]  # (brief, ontology) -> graph_id
    read_entities: Callable[[str], list]  # graph_id -> entity nodes
    make_generator: Callable[[Setup, str, Dict[str, Any]], Any]  # (setup, graph_id, ontology)


def _real_services() -> CrowdServices:
    from app.services.graph_builder import GraphBuilderService
    from app.services.oasis_profile_generator import OasisProfileGenerator, entity_kinds_from_ontology
    from app.services.ontology_generator import OntologyGenerator
    from app.services.text_processor import TextProcessor
    from app.services.zep_entity_reader import ZepEntityReader
    from app.utils.llm_client import LLMClient

    def make_ontology(setup: Setup, brief: str) -> Dict[str, Any]:
        m = setup.persona
        client = LLMClient(api_key=api_key(m), base_url=m.base_url, model=m.model)
        return OntologyGenerator(client).generate([brief], SIMULATION_REQUIREMENT)

    def make_graph(brief: str, ontology: Dict[str, Any]) -> str:
        zep_key = os.environ.get("ZEP_API_KEY")
        if not zep_key:
            raise MissingKey("API key not set: export ZEP_API_KEY (needed to build the graph)")
        builder = GraphBuilderService(api_key=zep_key)
        graph_id = builder.create_graph("twin2k-benchmark")
        builder.set_ontology(graph_id, ontology)
        chunks = TextProcessor.split_text(brief, 500, overlap=50)
        episodes = builder.add_text_batches(graph_id, chunks, 3)
        if not builder.wait_for_episodes(episodes):
            raise RuntimeError("Zep did not finish processing the brief in time")
        return graph_id

    def read_entities(graph_id: str) -> list:
        return ZepEntityReader().filter_defined_entities(graph_id, None, True).entities

    def make_generator(setup: Setup, graph_id: str, ontology: Dict[str, Any]):
        m = setup.persona
        return OasisProfileGenerator(
            api_key=api_key(m),
            base_url=m.base_url,
            model_name=m.model,
            graph_id=graph_id,
            entity_kinds=entity_kinds_from_ontology(ontology),
        )

    return CrowdServices(make_ontology, make_graph, read_entities, make_generator)


def crowd_hash(brief_text: str, setup: Setup, n: int, p_hash: str) -> str:
    """p_hash is prompts.prompt_hash(): the persona prompts are part of what made the crowd."""
    payload = json.dumps([brief_text, setup.persona.base_url, setup.persona.model, n, p_hash])
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _age_band(age: Optional[int]) -> str:
    if not isinstance(age, int):
        return "unknown"
    if age < 30:
        return "18-29"
    if age < 45:
        return "30-44"
    if age < 60:
        return "45-59"
    return "60+"


def _kind_of(ontology: Dict[str, Any], etype: str) -> Optional[str]:
    from app.services.oasis_profile_generator import entity_kinds_from_ontology

    return {k.lower(): v for k, v in entity_kinds_from_ontology(ontology).items()}.get(etype.lower())


def build_crowd(
    setup: Setup,
    n: int = 300,
    brief_path: Path = DEFAULT_BRIEF,
    out_dir: Path = DEFAULT_OUT,
    services: Optional[CrowdServices] = None,
) -> Path:
    brief = Path(brief_path).read_text()
    p_hash = prompt_hash()
    h = crowd_hash(brief, setup, n, p_hash)
    out_dir = Path(out_dir)
    path = out_dir / f"personas-{h}.jsonl"
    meta_path = out_dir / f"personas-{h}.meta.json"
    if path.exists() and meta_path.exists():
        return path

    svc = services or _real_services()
    ontology = svc.make_ontology(setup, brief)
    graph_id = svc.make_graph(brief, ontology)
    entities = svc.read_entities(graph_id)
    generator = svc.make_generator(setup, graph_id, ontology)

    kept, dropped = [], []
    for e in entities:
        etype = e.get_entity_type() or ""
        kind = _kind_of(ontology, etype)
        row = {"uuid": e.uuid, "name": e.name, "type": etype, "kind": kind}
        (kept if etype and generator._is_individual_entity(etype) else dropped).append((e, row))
    if len(kept) < MIN_ENTITIES:
        raise RuntimeError(
            f"Found {len(kept)} consumer entities, need at least {MIN_ENTITIES}. "
            "The brief or the ontology did not give enough shopper types."
        )

    # The persona maker quietly falls back to rule-based personas when the model
    # fails (bad key, rate limit). Count those so a bad run is never frozen.
    fallbacks = {"n": 0}
    fb_lock = threading.Lock()
    original_fallback = generator._generate_profile_rule_based

    def counting_fallback(*a, **kw):
        with fb_lock:
            fallbacks["n"] += 1
        return original_fallback(*a, **kw)

    generator._generate_profile_rule_based = counting_fallback

    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".jsonl.tmp")
    lock = threading.Lock()
    lines: List[str] = []

    with open(tmp, "w") as fh:

        def one(pid: int) -> None:
            entity, row = kept[pid % len(kept)]
            profile = generator.generate_profile_from_entity(entity, pid, use_llm=True)
            rec = {
                "persona_id": pid,
                "entity_uuid": entity.uuid,
                "entity_name": entity.name,
                "entity_type": row["type"],
                "profile": profile.to_reddit_format(),
            }
            line = json.dumps(rec, ensure_ascii=False)
            with lock:
                fh.write(line + "\n")
                fh.flush()
                lines.append(line)

        pool = ThreadPoolExecutor(max_workers=max(1, setup.concurrency))
        try:
            futures = [pool.submit(one, i) for i in range(n)]
            for f in as_completed(futures):
                f.result()
        except BaseException:
            pool.shutdown(wait=True, cancel_futures=True)  # stop spending calls
            tmp.unlink(missing_ok=True)
            raise
        pool.shutdown(wait=True)

    if fallbacks["n"] > MAX_FALLBACK_SHARE * n:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(
            f"{fallbacks['n']} of {n} personas fell back to rule-based generation "
            f"(limit {MAX_FALLBACK_SHARE:.0%}). Check the persona model key and rate limits. Nothing was frozen."
        )

    rows = sorted((json.loads(x) for x in lines), key=lambda r: r["persona_id"])
    tmp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))

    profiles = [r["profile"] for r in rows]
    meta = {
        "date": date.today().isoformat(),
        "hash": h,
        "prompt_hash": p_hash,
        "rule_based_fallbacks": fallbacks["n"],
        "n": n,
        "persona_model": {"base_url": setup.persona.base_url, "model": setup.persona.model},
        "graph_id": graph_id,
        "ontology": ontology,
        "entities_kept": [r for _, r in kept],
        "entities_dropped": [r for _, r in dropped],
        "age_band": dict(Counter(_age_band(p.get("age")) for p in profiles)),
        "gender": dict(Counter(p.get("gender") or "unknown" for p in profiles)),
        "country": dict(Counter(p.get("country") or "unknown" for p in profiles)),
    }
    meta_path.write_text(json.dumps(meta, indent=2, ensure_ascii=False))
    tmp.replace(path)  # the crowd file appears last, so a half-built crowd is never reused
    return path


def load_crowd(path: Path) -> List[dict]:
    with open(path) as fh:
        return [json.loads(line) for line in fh if line.strip()]
