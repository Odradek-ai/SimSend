"""`run`: send one condition's questions to a setup's models and write one JSON line per call.

Runs cost money, so three rules are enforced before the first call:
- Resume: a call whose key already has an `ok` or `unreadable` line in any run file of the same (condition,
  fingerprint, crowd hash, prompt hash) is skipped. `error` lines are retried.
- Sealed: without `sealed`, only development products are asked (plus the experiments, which are development-only).
  With it, only sealed products are asked, and only if no sealed run of the same (condition, fingerprint, prompt
  hash) exists yet. `resume` finishes that one run in its own file: its failed calls and the planned calls that
  have no line yet (the process was stopped before they were answered).
- Cost: the estimate is printed with the call count; above `max_cost`, or unknown, the run stops unless `yes`.

Calls go straight to the model APIs with `openai.AsyncOpenAI`, with the SDK's default retries and no temperature
or max_tokens, as OASIS's camel model is created in scripts/run_parallel_simulation.py. The run files also serve
the pipeline check (Task 8): see RunFile and read_lines.
"""

import asyncio
import hashlib
import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import prompts
from .crowd import load_crowd
from .data import Arm, Dataset, Experiment
from .prompts import prompt_hash
from .setups import Model, Setup, api_key, fingerprint
from .split import SEALED_PATH, load_prepared

PREPARED_DIR = Path("bench/data/twin2k/prepared")
RUN_DIR = Path("bench/data/twin2k/runs")
PRICE_WAVE = "w1_3"  # wave 4 is only for the retest
N_PRICES = 11
PRICES_PER_PRODUCT = 3
OUTPUT_TOKENS = {"direct": 300}
DEFAULT_OUTPUT_TOKENS = 100
DONE = ("ok", "unreadable")
PROGRESS_EVERY = 1000


class RunRefused(Exception):
    """The run was stopped before any call (sealed rule, cost cap, missing crowd)."""


# --- Assignment ---------------------------------------------------------------------------------------------------


def _hash_int(text: str) -> int:
    return int(hashlib.sha256(text.encode()).hexdigest(), 16)


def price_slots(crowd: list[dict]) -> dict[int, int]:
    """persona_id -> slot: the persona's position in the crowd ordered by entity, then by persona ID.

    Entities come in the order of their first persona. So an entity's personas hold consecutive slots, their rank
    within the entity sets the price offset, and every entity with at least 4 personas sees all 11 prices of every
    product, whatever the number of entities (persona_id alone locked each entity to 3 prices when that number was
    a multiple of 11). The whole crowd holds slots 0..N-1, so each price is asked equally often, within one.
    """
    first: dict[str, int] = {}
    for r in sorted(crowd, key=lambda r: r["persona_id"]):
        first.setdefault(str(r.get("entity_uuid", f"persona:{r['persona_id']}")), len(first))
    ordered = sorted(crowd, key=lambda r: (first[str(r.get("entity_uuid", f"persona:{r['persona_id']}"))],
                                           r["persona_id"]))
    return {r["persona_id"]: slot for slot, r in enumerate(ordered)}


def price_indices(slot: int, product_pos: int, k: int = PRICES_PER_PRODUCT) -> list[int]:
    """The price points asked in one slot for one product. Any 11 consecutive slots cover each point k times.

    The crowd conditions pass the persona's price_slots slot; the pipeline check passes the agent ID."""
    return [(3 * slot + j + 7 * product_pos) % N_PRICES for j in range(k)]


def platform_for(persona_id: int, key: str) -> str:
    return "twitter" if _hash_int(f"{persona_id}:{key}") % 2 == 0 else "reddit"


def experiment_arm_for(persona_id: int, experiment: Experiment) -> Arm:
    # A different hash input from the platform's ("exp:<id>"), so the arm and the model are not tied together.
    return experiment.arms[_hash_int(f"{persona_id}:arm:{experiment.id}") % len(experiment.arms)]


# --- Planning -----------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Call:
    key: str  # the resume key, unique within (condition, fingerprint, crowd hash, prompt hash)
    messages: list[dict]
    model_role: str  # "twitter" or "reddit": which of the setup's agent models answers
    condition: str
    meta: dict = field(default_factory=dict)  # persona_id, product_id, price_index, price, experiment, arm,
    # platform, parse ("choice" / "number" / "percent") and options


def _meta(**kw) -> dict:
    base = {"persona_id": None, "product_id": None, "price_index": None, "price": None, "experiment": None,
            "arm": None, "platform": None, "parse": "choice", "options": ()}
    base.update(kw)
    return base


def _prices(dataset: Dataset) -> dict[tuple[str, int], float]:
    return {(c.product_id, c.price_index): c.price for c in dataset.cells if c.wave == PRICE_WAVE}


def _questions(dataset: Dataset, crowd: list[dict], products: list[str]):
    """(persona_id, key, platform key, user text, meta) for every question a persona answers."""
    by_id = {p.id: p for p in dataset.products}
    positions = {pid: pos for pos, pid in enumerate(sorted(by_id))}
    prices = _prices(dataset)
    slots = price_slots(crowd)
    texts: dict[tuple[str, int], str] = {}
    for record in crowd:
        pid = record["persona_id"]
        for product_id in sorted(products):
            product = by_id[product_id]
            for index in price_indices(slots[pid], positions[product_id]):
                price = prices[(product_id, index)]
                if (product_id, index) not in texts:
                    texts[(product_id, index)] = prompts.interview_text(
                        prompts.pricing_question(dataset.pricing_question, product, price), dataset.pricing_options)
                yield (pid, f"{pid}:{product_id}:{index}", f"{product_id}:{index}", texts[(product_id, index)],
                       _meta(persona_id=pid, product_id=product_id, price_index=index, price=price,
                             options=tuple(dataset.pricing_options)))
        for experiment in dataset.experiments:
            arm = experiment_arm_for(pid, experiment)
            text = prompts.interview_text(prompts.experiment_question(arm), arm.options)
            yield (pid, f"{pid}:exp:{experiment.id}:{arm.condition}", f"exp:{experiment.id}", text,
                   _meta(persona_id=pid, experiment=experiment.id, arm=arm.condition,
                         parse="choice" if arm.options else "number", options=tuple(arm.options)))


def _crowd_calls(dataset: Dataset, crowd: list[dict], products: list[str], setup: Setup | None) -> list[Call]:
    profiles = {r["persona_id"]: r["profile"] for r in crowd}
    system_cache: dict[tuple[int, str], list[dict] | None] = {}

    def messages(pid: int, platform: str, text: str) -> list[dict]:
        # The system messages don't depend on the question; build them once per persona and platform.
        if (pid, platform) not in system_cache:
            probe = prompts.persona_messages(profiles[pid], platform, "")
            reusable = probe[-1] == {"role": "user", "content": ""}
            system_cache[(pid, platform)] = probe[:-1] if reusable else None
        head = system_cache[(pid, platform)]
        if head is None:
            return prompts.persona_messages(profiles[pid], platform, text)
        return [*head, {"role": "user", "content": text}]

    calls = []
    for pid, key, platform_key, text, meta in _questions(dataset, crowd, products):
        platform = platform_for(pid, platform_key)
        meta["platform"] = platform
        calls.append(Call(f"{key}:{platform}", messages(pid, platform, text), platform, "crowd", meta))
    return calls


def _faceless_calls(dataset: Dataset, crowd: list[dict], products: list[str], setup: Setup | None) -> list[Call]:
    calls = []
    for _pid, key, _platform_key, text, meta in _questions(dataset, crowd, products):
        meta["platform"] = "twitter"
        calls.append(Call(key, prompts.faceless_messages(text), "twitter", "faceless", meta))
    return calls


def _direct_calls(dataset: Dataset, crowd: list[dict], products: list[str], setup: Setup | None) -> list[Call]:
    roles = ["twitter"]
    if setup is not None and (setup.reddit.base_url, setup.reddit.model) != (setup.twitter.base_url,
                                                                            setup.twitter.model):
        roles.append("reddit")
    by_id = {p.id: p for p in dataset.products}
    calls = []
    for role in roles:
        for c in sorted((c for c in dataset.cells if c.wave == PRICE_WAVE and c.product_id in set(products)),
                        key=lambda c: (c.product_id, c.price_index)):
            meta = _meta(product_id=c.product_id, price_index=c.price_index, price=c.price, platform=role,
                         parse="percent")
            calls.append(Call(f"direct:{c.product_id}:{c.price_index}:{role}",
                              prompts.direct_messages(by_id[c.product_id], c.price), role, "direct", meta))
    return calls


# The predictor interface: each condition turns (dataset, crowd, products, setup) into calls. Option A's real-person
# twins will add one entry here.
CONDITIONS: dict[str, Callable[[Dataset, list[dict], list[str], Setup], list[Call]]] = {
    "crowd": _crowd_calls,
    "faceless": _faceless_calls,
    "direct": _direct_calls,
}


def plan_calls(condition: str, dataset: Dataset, crowd: list[dict], products: list[str],
               setup: Setup | None = None) -> list[Call]:
    """All calls of one condition. `direct` needs the setup to know whether the Reddit model differs."""
    if condition not in CONDITIONS:
        raise ValueError(f"unknown condition {condition!r} (expected one of {', '.join(CONDITIONS)})")
    return CONDITIONS[condition](dataset, crowd, products, setup)


def planned_keys(condition: str, dataset: Dataset, crowd: list[dict], products: list[str],
                 direct_roles: tuple[str, ...] = ("twitter",)) -> set[str]:
    """The keys plan_calls would give, without building any message (the report counts a run's planned calls).
    `direct` has no setup here: direct_roles says which model roles it ran on."""
    if condition not in CONDITIONS:
        raise ValueError(f"unknown condition {condition!r} (expected one of {', '.join(CONDITIONS)})")
    if condition == "direct":
        return {f"direct:{c.product_id}:{c.price_index}:{role}" for role in direct_roles for c in dataset.cells
                if c.wave == PRICE_WAVE and c.product_id in set(products)}
    questions = _questions(dataset, crowd, products)
    if condition == "faceless":
        return {key for _pid, key, _pk, _text, _meta in questions}
    return {f"{key}:{platform_for(pid, platform_key)}" for pid, key, platform_key, _text, _meta in questions}


def _model(setup: Setup, role: str) -> Model:
    return setup.twitter if role == "twitter" else setup.reddit


def estimate_cost(calls: list[Call], setup: Setup) -> float | None:
    """EUR: characters / 4 input tokens, 100 output tokens per answer (300 for direct). None if a price is unknown."""
    total = 0.0
    for call in calls:
        model = _model(setup, call.model_role)
        if model.price_in is None or model.price_out is None:
            return None
        chars = sum(len(m["content"]) for m in call.messages)
        out = OUTPUT_TOKENS.get(call.condition, DEFAULT_OUTPUT_TOKENS)
        total += chars / 4 * model.price_in / 1e6 + out * model.price_out / 1e6
    return total


# --- Run files ----------------------------------------------------------------------------------------------------


def read_lines_of(path: Path) -> list[dict]:
    """The lines of one run file. A line torn by a crash mid-write is skipped.

    A resumed run appends its retries to its own file, so one key can have an `error` line and a later `ok` line:
    the last line per key is the one that counts.
    """
    out = []
    with open(path, encoding="utf-8") as fh:
        for raw in fh:
            if raw.strip():
                try:
                    out.append(json.loads(raw))
                except json.JSONDecodeError:
                    continue
    return out


def read_lines(run_dir: Path) -> list[dict]:
    """Every line of every run file in run_dir."""
    return [line for path in sorted(Path(run_dir).glob("*.jsonl")) for line in read_lines_of(path)]


def new_run_id(run_dir: Path, label: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    run_id, n = f"{stamp}-{label}", 1
    while (Path(run_dir) / f"{run_id}.jsonl").exists():
        n += 1
        run_id = f"{stamp}-{label}-{n}"
    return run_id


class RunFile:
    """Appends JSON lines to run_dir/<run_id>.jsonl, flushing each one. The file is created on the first line."""

    def __init__(self, run_dir: Path, run_id: str):
        self.path = Path(run_dir) / f"{run_id}.jsonl"
        self._fh = None

    def write(self, record: dict) -> None:
        if self._fh is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fh = open(self.path, "a", encoding="utf-8")
        self._fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        self._fh.flush()

    def close(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None


# --- Running ------------------------------------------------------------------------------------------------------


def _default_client(model: Model):
    from openai import AsyncOpenAI

    return AsyncOpenAI(api_key=api_key(model), base_url=model.base_url)


def _parse(call: Call, reply: str):
    kind = call.meta["parse"]
    if kind == "percent":
        return prompts.parse_percent(reply)
    if kind == "number":
        return prompts.parse_number(reply)
    return prompts.parse_choice(reply, call.meta["options"])


def _crowd_hash(crowd_path: Path, p_hash: str) -> str:
    """The crowd's hash, from its meta file. Refused unless the crowd was built with the current prompt hash: the
    persona prompts made the crowd, so after a prompt change the old crowd would carry the new hash's label."""
    meta_path = crowd_path.with_name(crowd_path.name.removesuffix(".jsonl") + ".meta.json")
    if not meta_path.exists():
        raise RunRefused(f"crowd meta file missing: {meta_path} (rebuild the crowd with the personas command)")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    built_with = meta.get("prompt_hash")
    if built_with != p_hash:
        why = ("records no prompt hash" if built_with is None
               else f"was built with prompt hash {built_with[:12]}..., the prompts now hash to {p_hash[:12]}...")
        raise RunRefused(f"the crowd {crowd_path.name} {why}; rebuild the crowd with the personas command (it "
                         "writes a new crowd file) and pass that file with --crowd")
    return meta["hash"]


def _fmt_cost(cost: float | None) -> str:
    return "unknown (a model has no price)" if cost is None else f"€{cost:.2f}"


async def run(condition: str, setups: list[Setup], sealed: bool, max_cost: float, yes: bool, run_dir: Path,
              client_factory=None, *, prepared_dir: Path = PREPARED_DIR, crowd_path: Path | None = None,
              sealed_path: Path = SEALED_PATH, resume: str | None = None) -> str:
    """Run one condition on each setup. Returns the run ID; lines go to run_dir/<run-id>.jsonl.

    `resume` continues an earlier run in its own file: it asks that run's planned calls that have no answer yet,
    those whose last line is `error` and those with no line at all (still pending when the process was stopped).
    Every line of that file must match this invocation's condition, sealed flag, crowd hash and prompt hash, and
    have the fingerprint of one of these setups, so the plan is the run's own (same crowd, products, prompts and
    models): it never asks a key outside it, and a given setup with no line in the file gets no calls. It is the
    only way to go on with a sealed run once it exists.

    Raises RunRefused, before any call, for duplicate setups, a second sealed run, a run ID that can't be resumed,
    a missing crowd, or a cost above max_cost (or unknown) without `yes`.
    """
    if condition not in CONDITIONS:
        raise ValueError(f"unknown condition {condition!r} (expected one of {', '.join(CONDITIONS)})")
    _refuse_duplicate_setups(setups)
    if resume is not None:
        _check_run_id(resume)
    run_dir = Path(run_dir)
    dataset = load_prepared(prepared_dir)
    sealed_ids = set(json.loads(Path(sealed_path).read_text(encoding="utf-8")))
    all_ids = {p.id for p in dataset.products}
    if not sealed_ids <= all_ids:
        raise RunRefused(f"sealed.json names unknown products: {sorted(sealed_ids - all_ids)}")
    products = sorted(sealed_ids if sealed else all_ids - sealed_ids)
    if sealed:
        dataset = replace(dataset, experiments=[])  # the experiments are development-only

    if condition == "direct":
        crowd, c_hash = [], None
    else:
        if crowd_path is None or not Path(crowd_path).exists():
            raise RunRefused(f"the {condition} condition needs a crowd file (got {crowd_path})")
        crowd = load_crowd(Path(crowd_path))
    p_hash = prompt_hash()
    if condition != "direct":
        c_hash = _crowd_hash(Path(crowd_path), p_hash)

    previous = read_lines(run_dir) if run_dir.exists() else []
    fingerprints = {s.name: fingerprint(s) for s in setups}
    resumed: set[str] | None = None  # when resuming: the fingerprints of the resumed run
    if resume is not None:
        resumed = _check_resumable(run_dir, resume, condition=condition, sealed=sealed, crowd_hash=c_hash,
                                   prompt_hash=p_hash, fingerprints=set(fingerprints.values()))
    if sealed:
        for s in setups:
            # A sealed run that exists may only be resumed (same run ID); any other sealed run is refused.
            if any(x.get("sealed") is True and x.get("condition") == condition
                   and x.get("fingerprint") == fingerprints[s.name] and x.get("prompt_hash") == p_hash
                   and x.get("run_id") != resume
                   for x in previous):
                raise RunRefused(f"a sealed {condition} run already exists for setup {s.name!r} with this prompt "
                                 "hash; a sealed run is allowed once per (setup, prompt hash). Finish it with "
                                 "--resume <its run ID>")
    done = {(x.get("condition"), x.get("fingerprint"), x.get("crowd_hash"), x.get("prompt_hash"), x.get("key"))
            for x in previous if x.get("status") in DONE}

    plans: list[tuple[Setup, list[Call]]] = []
    total_cost: float | None = 0.0
    for s in setups:
        planned = plan_calls(condition, dataset, crowd, products, s)
        todo = [c for c in planned if (condition, fingerprints[s.name], c_hash, p_hash, c.key) not in done]
        if resumed is not None and fingerprints[s.name] not in resumed:
            # Not part of the resumed run: resuming never adds a setup.
            print(f"{condition} on {s.name}: not part of run {resume}, nothing to run")
            plans.append((s, []))
            continue
        cost = estimate_cost(todo, s)
        total_cost = None if cost is None or total_cost is None else total_cost + cost
        print(f"{condition} on {s.name}: {len(planned)} calls planned, {len(planned) - len(todo)} already done, "
              f"{len(todo)} to run, estimated {_fmt_cost(cost)}")
        plans.append((s, todo))
    n_todo = sum(len(t) for _, t in plans)
    print(f"Total: {n_todo} calls, estimated {_fmt_cost(total_cost)} (cap €{max_cost:.2f})")

    run_id = resume if resume is not None else new_run_id(run_dir, f"{condition}-sealed" if sealed else condition)
    if n_todo == 0:
        print("Nothing to run: every call already has an answer.")
        return run_id
    if not yes and (total_cost is None or total_cost > max_cost):
        raise RunRefused(f"estimated cost {_fmt_cost(total_cost)} for {n_todo} calls is above the cap "
                         f"€{max_cost:.2f} or unknown; rerun with --yes to go ahead")

    factory = client_factory or _default_client
    clients: dict[tuple[str, str, str], object] = {}
    for s, todo in plans:
        for role in {c.model_role for c in todo}:
            m = _model(s, role)
            if (m.base_url, m.model, m.key_env) not in clients:
                clients[(m.base_url, m.model, m.key_env)] = factory(m)

    out = RunFile(run_dir, run_id)
    tally: dict[str, Counter] = defaultdict(Counter)

    async def one(s: Setup, sem: asyncio.Semaphore, call: Call) -> None:
        m = _model(s, call.model_role)
        line = {
            "run_id": run_id, "condition": condition, "setup": s.name, "fingerprint": fingerprints[s.name],
            "crowd_hash": c_hash, "prompt_hash": p_hash, "sealed": sealed, "key": call.key,
            **{k: call.meta[k] for k in ("persona_id", "product_id", "price_index", "price", "experiment", "arm",
                                         "platform")},
            "model_role": call.model_role, "requested_model": m.model, "base_url": m.base_url,
            "returned_model": None, "answer": None, "raw": None, "prompt_tokens": None, "completion_tokens": None,
        }
        async with sem:
            line["date"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            try:
                response = await clients[(m.base_url, m.model, m.key_env)].chat.completions.create(
                    model=m.model, messages=call.messages)
                # Inside the try: a malformed reply (no choices, e.g. a content filter) is this call's error only.
                raw = response.choices[0].message.content or ""
                usage = getattr(response, "usage", None)
                answer = _parse(call, raw)
                result = dict(
                    returned_model=getattr(response, "model", None), raw=raw, answer=answer,
                    prompt_tokens=getattr(usage, "prompt_tokens", None),
                    completion_tokens=getattr(usage, "completion_tokens", None),
                    status="unreadable" if answer is None else "ok",
                )
            except Exception as e:  # the SDK has retried already; record and carry on
                result = dict(status="error", error=f"{type(e).__name__}: {e}")
            line.update(result)
        out.write(line)
        tally[s.name][line["status"]] += 1
        finished = sum(sum(c.values()) for c in tally.values())
        if finished % PROGRESS_EVERY == 0:
            print(f"{finished} of {n_todo} calls done")

    try:
        # return_exceptions: one call that fails in an unforeseen way (say, writing its line) never stops its
        # siblings; the first such failure is raised once all of them have finished.
        results = await asyncio.gather(*(one(s, sem, c) for s, todo in plans
                                         for sem in [asyncio.Semaphore(max(1, s.concurrency))] for c in todo),
                                       return_exceptions=True)
        failures = [r for r in results if isinstance(r, BaseException)]
        if failures:
            raise failures[0]
    finally:
        out.close()
        _print_summary(condition, tally)
        for client in clients.values():
            close = getattr(client, "close", None)
            if close is not None:
                await close()
    print(f"Run file: {out.path}")
    return run_id


def _refuse_duplicate_setups(setups: list[Setup]) -> None:
    """The same setup twice in one run would pay for the same calls twice."""
    names = Counter(s.name for s in setups)
    prints = Counter(fingerprint(s) for s in setups)
    if any(n > 1 for n in names.values()):
        raise RunRefused(f"setup named twice: {sorted(k for k, n in names.items() if n > 1)}")
    if any(n > 1 for n in prints.values()):
        same = [s.name for s in setups if prints[fingerprint(s)] > 1]
        raise RunRefused(f"the same models given twice under different names: {same}")


def _check_run_id(run_id: str) -> None:
    if not run_id or run_id in (".", "..") or "/" in run_id or "\\" in run_id or ".." in run_id:
        raise RunRefused(f"not a run ID: {run_id!r} (give the file name without .jsonl, no path)")


def _check_resumable(run_dir: Path, run_id: str, *, condition: str, sealed: bool, crowd_hash: str | None,
                     prompt_hash: str, fingerprints: set[str]) -> set[str]:
    """Refuse unless every line of the run matches this invocation; return the fingerprints the run holds.

    The calls to make are then that run's plan (same condition, products, crowd, prompts and models) minus the keys
    already answered: errors and calls with no line yet are both asked."""
    path = Path(run_dir) / f"{run_id}.jsonl"
    lines = read_lines_of(path) if path.exists() else []
    if not lines:
        raise RunRefused(f"cannot resume {run_id!r}: no run file with lines at {path}")
    wanted = {"condition": condition, "sealed": sealed, "crowd_hash": crowd_hash, "prompt_hash": prompt_hash}
    for name, value in wanted.items():
        found = {x.get(name) for x in lines}
        if found != {value}:
            raise RunRefused(f"cannot resume {run_id!r}: its {name} is {sorted(map(str, found))}, this run's is "
                             f"{value!r}")
    found = {x.get("fingerprint") for x in lines}
    if not found <= fingerprints:
        raise RunRefused(f"cannot resume {run_id!r}: its fingerprint {sorted(map(str, found - fingerprints))} "
                         "belongs to none of the given setups")
    return found


def _print_summary(condition: str, tally: dict[str, Counter]) -> None:
    for setup_name, counts in tally.items():
        n = sum(counts.values())
        parts = ", ".join(f"{s} {counts[s]} ({counts[s] / n:.1%})" for s in ("ok", "unreadable", "error"))
        print(f"{condition} on {setup_name}: {n} lines: {parts}")
