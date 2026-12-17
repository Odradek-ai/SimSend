"""`report`: turn run files into the Markdown report the owner reads.

Run lines are pooled by run group, (condition, fingerprint, crowd hash, prompt hash, sealed): picking one run file
brings in every run file of its group, in file order, and the last line per key counts (stats.final_lines). That
is how a run that was continued by a later run, or resumed, is read as one.

Numbers are fractions inside and percentage points in the report. Nothing here calls a model or the network.
"""

import json
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from . import stats
from .crowd import _age_band
from .data import Dataset
from .runner import DONE, planned_keys, read_lines_of
from .split import SEALED_PATH, load_prepared

PREPARED_DIR = Path("bench/data/twin2k/prepared")
RUN_DIR = Path("bench/data/twin2k/runs")
CROWD_DIR = Path("bench/data/twin2k")
REPORT_DIR = Path("bench/data/twin2k/reports")
B = 2000
SEED = 20261217

ATTRIBUTION = ("Data: Twin-2K-500 (Toubia et al., 2025), Hugging Face LLM-Digital-Twin/Twin-2K-500, "
               "licensed CC BY 4.0.")
LICENCE_NOTE = ("Licence: https://creativecommons.org/licenses/by/4.0/. Shares computed from the raw survey answers; "
                "question wording as in the dataset.")
REAL_SAMPLE = "2,058 US adults on Prolific, quota-matched to the US by age, sex and ethnicity"
CONDITION_ORDER = {"crowd": 0, "faceless": 1, "direct": 2}


@dataclass
class Group:
    """All lines of one run group, after the last-line-per-key rule."""

    condition: str
    fingerprint: str | None
    crowd_hash: str | None
    prompt_hash: str | None
    sealed: bool
    setups: list[str] = field(default_factory=list)
    run_ids: list[str] = field(default_factory=list)
    lines: list[dict] = field(default_factory=list)

    @property
    def key(self) -> tuple:
        return (self.condition, self.fingerprint, self.crowd_hash, self.prompt_hash, self.sealed)

    @property
    def setup(self) -> str:
        return "+".join(self.setups) or "?"

    @property
    def first_date(self) -> str:
        return min((x["date"] for x in self.lines if x.get("date")), default="")

    @property
    def last_date(self) -> str:
        return max((x["date"] for x in self.lines if x.get("date")), default="")

    @property
    def label(self) -> str:
        return f"{self.condition}{' sealed' if self.sealed else ''} on {self.setup}"


def _group_key(x: dict) -> tuple:
    return (x.get("condition"), x.get("fingerprint"), x.get("crowd_hash"), x.get("prompt_hash"),
            bool(x.get("sealed")))


def _read_run_dir(run_dir: Path) -> dict[str, list[dict]]:
    return {p.stem: read_lines_of(p) for p in sorted(Path(run_dir).glob("*.jsonl"))}


def _all_groups(files: dict[str, list[dict]]) -> dict[tuple, Group]:
    raw: dict[tuple, list[dict]] = defaultdict(list)
    groups: dict[tuple, Group] = {}
    for run_id in sorted(files):
        for x in files[run_id]:
            key = _group_key(x)
            if key not in groups:
                groups[key] = Group(*key)
            g = groups[key]
            if run_id not in g.run_ids:
                g.run_ids.append(run_id)
            if x.get("setup") and x["setup"] not in g.setups:
                g.setups.append(x["setup"])
            raw[key].append(x)
    for key, g in groups.items():
        g.lines = stats.final_lines(raw[key])
    return groups


def default_run_ids(run_dir: Path) -> list[str]:
    """The latest run file of each (condition, sealed): development and sealed results are reported apart."""
    latest: dict[tuple, str] = {}
    for run_id, lines in _read_run_dir(run_dir).items():
        for key in {(x.get("condition"), bool(x.get("sealed"))) for x in lines}:
            if key not in latest or run_id > latest[key]:
                latest[key] = run_id
    return sorted(set(latest.values()))


def crowd_adds_value(diff: float, low: float, high: float) -> bool:
    """crowd minus direct MAE: crowd adds value if its MAE is lower and the 95% interval lies wholly below 0."""
    return diff < 0 and high < 0


def verdict_head(lower: bool, diff: float, low: float, high: float) -> str:
    """The verdict line. `lower`: crowd's sealed MAE (each condition on its own answered cells) is below direct's;
    diff, low, high: bootstrap_diff of crowd minus direct on the cells both answered."""
    if lower and crowd_adds_value(diff, low, high):
        return "**Verdict: crowd adds value.**"
    if not lower:
        return "**Verdict: crowd does not add value.** Its MAE is not lower than `direct`'s."
    if diff >= 0:
        return ("**Verdict: crowd does not add value.** Its MAE is lower over the cells it answered, but on the cells "
                "both conditions answered it is not lower than `direct`'s: the two runs answered different cells.")
    return ("**Verdict: crowd does not add value.** Its MAE is lower, but the 95% interval of the difference does not "
            "lie wholly below 0, so the difference could be noise.")


# --- Formatting ---------------------------------------------------------------------------------------------------


def _pts(x: float | None, signed: bool = False) -> str:
    if x is None:
        return "n/a"
    return f"{x * 100:+.1f}" if signed else f"{x * 100:.1f}"


def _num(x: float | None, digits: int = 2) -> str:
    return "n/a" if x is None else f"{round(x, digits) + 0.0:.{digits}f}"  # + 0.0: no "-0.00"


def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.1%}"


def _value(x: float | None, kind: str) -> str:
    if x is None:
        return "n/a"
    return _pts(x, signed=True) + " pts" if kind == "choice" else f"{x:+,.6g}"


def _date(iso: str) -> str:
    return iso[:10] if iso else "?"


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name).strip("_") or "report"


# --- Crowd --------------------------------------------------------------------------------------------------------


def _crowd_files(crowd_dir: Path, crowd_hash: str) -> tuple[list[dict] | None, dict | None]:
    path = Path(crowd_dir) / f"personas-{crowd_hash}.jsonl"
    meta_path = Path(crowd_dir) / f"personas-{crowd_hash}.meta.json"
    rows = None
    if path.exists():
        with open(path, encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else None
    return rows, meta


def entity_map(rows: list[dict]) -> dict[int, str]:
    """persona_id -> entity_uuid, from a crowd file's rows."""
    return {r["persona_id"]: r["entity_uuid"] for r in rows}


def _count_table(title: str, counts: Counter) -> list[str]:
    n = sum(counts.values())
    out = [f"| {title} | Personas | Share |", "|---|---:|---:|"]
    for k, v in sorted(counts.items(), key=lambda kv: (-kv[1], str(kv[0]))):
        out.append(f"| {k} | {v} | {v / n:.0%} |")
    return out + [""]


def _crowd_section(groups: list[Group], crowd_dir: Path) -> list[str]:
    out = ["## The crowd", ""]
    hashes = sorted({g.crowd_hash for g in groups if g.crowd_hash})
    if not hashes:
        out += ["No crowd in these runs (`direct` asks the model without personas).", ""]
    for h in hashes:
        rows, meta = _crowd_files(crowd_dir, h)
        out += [f"### Crowd `{h}`", ""]
        if rows is None:
            out += [f"Crowd file `personas-{h}.jsonl` not found in `{crowd_dir}`.", ""]
            continue
        if meta is not None:
            kept, dropped = meta.get("entities_kept", []), meta.get("entities_dropped", [])
            names = lambda es: ", ".join(f"{e.get('name')} ({e.get('type')})" for e in es) or "none"  # noqa: E731
            out += [f"- Personas: {len(rows)}, made on {meta.get('date', '?')} by "
                    f"{meta.get('persona_model', {}).get('model', '?')}.",
                    f"- Entities kept ({len(kept)}): {names(kept)}.",
                    f"- Entities dropped ({len(dropped)}): {names(dropped)}.",
                    f"- Personas that fell back to rule-based generation: {meta.get('rule_based_fallbacks', '?')}.",
                    ""]
        else:
            out += [f"- Personas: {len(rows)} (meta file missing: entities kept and dropped unknown).", ""]
        profiles = [r.get("profile") or {} for r in rows]
        out += ["Demographics of the simulated crowd, from the persona rows:", ""]
        out += _count_table("Age band", Counter(_age_band(p.get("age")) for p in profiles))
        out += _count_table("Gender", Counter(p.get("gender") or "unknown" for p in profiles))
        out += _count_table("Country", Counter(p.get("country") or "unknown" for p in profiles))
    out += [f"Real sample: {REAL_SAMPLE}.", ""]
    return out


# --- Sections -----------------------------------------------------------------------------------------------------


def _setups_section(groups: list[Group]) -> list[str]:
    out = ["## Setups, models and dates", "",
           "| Run group | Setup | Models (requested → returned) | Dates | Prompt hash | Crowd | Run files |",
           "|---|---|---|---|---|---|---|"]
    flags = []
    returned_by: dict[tuple, dict[str, set]] = defaultdict(lambda: defaultdict(set))
    for g in groups:
        models: dict[tuple, set] = defaultdict(set)
        for x in g.lines:
            if x.get("status") == "error":
                continue
            req, got = x.get("requested_model"), x.get("returned_model")
            host = urlparse(x.get("base_url") or "").hostname or "?"
            models[(x.get("model_role"), req, host)].add(got)
            if got is not None:
                returned_by[(g.setup, x.get("model_role"), req, host)][got].add(g.label)
                if got != req:
                    flags.append(f"**Flag:** {g.label}: requested `{req}`, the API returned `{got}`.")
        cell = "<br>".join(f"{role}: `{req}` @ {host} → {', '.join(f'`{m}`' for m in sorted(map(str, got)))}"
                           for (role, req, host), got in sorted(models.items(), key=lambda kv: str(kv[0])))
        dates = f"{_date(g.first_date)} to {_date(g.last_date)}"
        out.append(f"| {g.label} | {g.setup} | {cell or 'n/a'} | {dates} | `{g.prompt_hash}` | "
                   f"{'`' + g.crowd_hash + '`' if g.crowd_hash else '-'} | {', '.join(g.run_ids)} |")
    for (setup, role, req, host), got in sorted(returned_by.items(), key=lambda kv: str(kv[0])):
        if len(got) > 1:
            where = "; ".join(f"`{m}` in {', '.join(sorted(labels))}" for m, labels in sorted(got.items()))
            flags.append(f"**Flag:** setup {setup}, {role} model `{req}`: the returned name differs between runs "
                         f"({where}). Scores measure the model as of each run's date.")
    out.append("")
    out += list(dict.fromkeys(flags)) or ["No model name changes: every returned name equals the requested one."]
    return out + [""]


def _entries(groups: list[Group]) -> list[tuple[str, Group, list[dict]]]:
    """(row label, group, lines) per pricing row. `direct` gets a row per model role; the Reddit one is a side
    result."""
    out = []
    for g in sorted(groups, key=lambda g: (CONDITION_ORDER.get(g.condition, 9), g.setup, g.first_date)):
        if g.condition == "direct":
            for role in sorted({x.get("model_role") for x in g.lines}, key=lambda r: (r != "twitter", str(r))):
                label = "direct" if role == "twitter" else f"direct ({role} model)"
                out.append((label, g, [x for x in g.lines if x.get("model_role") == role]))
        elif g.condition in CONDITION_ORDER:
            out.append((g.condition, g, g.lines))
    return out


def _pricing_section(groups: list[Group], dataset: Dataset, dev: list[str], sealed: list[str], b: int) -> list[str]:
    out = ["## Pricing", "",
           "MAE: mean absolute difference between the simulated and real buy share per cell (one product at one "
           "price), in percentage points. Bias: mean simulated minus real share (above 0: the simulated crowd buys "
           "more). Slope ratio: mean simulated over mean real least-squares slope of share on price (0% to 200% of "
           "the regular price), per product; 1 means as price-sensitive as real people. Curve corr: Pearson "
           "correlation of the simulated and real demand curve per product, averaged. Real shares are wave 1-3 "
           "answers. Unreadable answers are left out of the shares.", ""]
    for title, products, is_sealed in (("Development products", dev, False), ("Sealed products", sealed, True)):
        out += [f"### {title} ({len(products)})", ""]
        rows = [e for e in _entries(groups) if e[1].sealed == is_sealed]
        if not rows:
            out += ["No runs.", ""]
            continue
        real = [c for c in dataset.cells if c.product_id in set(products)]
        out += ["| Condition | Setup | MAE (pts) | Sample floor (pts) | Bias (pts) | Slope ratio | Curve corr | "
                "Cells used / skipped | Answers per cell | Unreadable |",
                "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|"]
        for label, g, lines in rows:
            cells = stats.sim_cells(lines, g.condition)
            s = stats.score_pricing(real, cells, products)
            floor = _pts(_real_floor(real, cells, b) if g.condition == "direct" else _floor(real, cells, b))
            per_cell = s["answers"] / s["cells_used"] if s["cells_used"] else None
            out.append(f"| {label} | {g.setup} | {_pts(s['mae'])} | {floor} | {_pts(s['bias'], True)} | "
                       f"{_num(s['slope_ratio'])} | {_num(s['mean_curve_corr'])} | "
                       f"{s['cells_used']} / {s['cells_skipped']} | {_num(per_cell, 1)} | "
                       f"{_pct(s['unreadable_rate'])} |")
        retest = stats.retest_mae(real)
        n_real = [c.yes + c.no for c in real if c.wave == stats.SCORE_WAVE]
        out += ["",
                f"- Retest (the same real people asked again about two weeks later): "
                f"{_pts(retest) + ' pts' if retest is not None else 'not available'}.",
                "- Sample floor: the MAE two perfect samplers of these sizes would still show (the simulated "
                "answers per cell against the real ones), by bootstrap. No simulator can reliably beat it.",
                "- For `direct`, the floor counts only the real side's noise (the expected gap between the real "
                "share and the true share, by the same bootstrap), because `direct` gives one estimate per cell and "
                "draws no sample. The crowd's floor is higher because the crowd is itself a sample of answers per "
                "cell, with sampling noise of its own.",
                f"- Real answers per cell: {min(n_real, default=0)} to {max(n_real, default=0)}.", ""]
    return out


def _floor(real, cells: dict, b: int) -> float | None:
    n = {k: round(v[0] + v[1]) for k, v in cells.items() if round(v[0] + v[1]) > 0}
    try:
        return stats.sample_floor(real, n, b=b)
    except ValueError:
        return None


def _real_floor(real, cells: dict, b: int) -> float | None:
    try:
        return stats.real_floor(real, [k for k, v in cells.items() if v[0] + v[1] > 0], b=b)
    except ValueError:
        return None


def _entity_of(crowd_dir: Path, crowd_hash: str | None) -> dict[int, str] | None:
    if not crowd_hash:
        return None
    rows, _ = _crowd_files(crowd_dir, crowd_hash)
    return entity_map(rows) if rows is not None else None


def _completeness(g: Group, dataset: Dataset, sealed: list[str], crowd_dir: Path) -> tuple[int | None, int]:
    """(planned, answered) calls of a sealed run group. Planned: what the runner plans for it (its crowd, the sealed
    products, no experiments); None when its crowd file is missing. Answered: planned keys whose last line is ok or
    unreadable. A `direct` run counts the Reddit model's calls only when it has Reddit lines."""
    if g.condition == "direct":
        crowd, roles = [], ("twitter",) + (("reddit",) if any(x.get("model_role") == "reddit"
                                                              for x in g.lines) else ())
    elif g.condition in CONDITION_ORDER:
        crowd, roles = (_crowd_files(crowd_dir, g.crowd_hash)[0] if g.crowd_hash else None), ("twitter",)
    else:
        crowd, roles = None, ()
    if crowd is None:
        return None, sum(1 for x in g.lines if x.get("status") in DONE)
    planned = planned_keys(g.condition, replace(dataset, experiments=[]), crowd, sealed, roles)
    return len(planned), sum(1 for x in g.lines if x.get("key") in planned and x.get("status") in DONE)


def _complete(counts: tuple[int | None, int]) -> bool:
    planned, answered = counts
    return planned is not None and answered >= planned


def _completeness_table(groups: list[Group], dataset: Dataset, sealed: list[str], crowd_dir: Path) -> list[str]:
    rows = [g for g in groups if g.sealed and g.condition in CONDITION_ORDER]
    if not rows:
        return []
    out = ["### Sealed runs: planned against answered", "",
           "Answered: planned calls whose last line is ok or unreadable (errors and calls with no line are not). A "
           "sealed run is read for the verdict only once every planned call is answered; an interrupted one is "
           "finished with `--resume`.", "",
           "| Run group | Run files | Planned | Answered | Status |", "|---|---|---:|---:|---|"]
    for g in rows:
        planned, answered = _completeness(g, dataset, sealed, crowd_dir)
        status = "complete" if _complete((planned, answered)) else "**incomplete**"
        shown = "unknown (crowd file missing)" if planned is None else str(planned)
        out.append(f"| {g.label} | {', '.join(g.run_ids)} | {shown} | {answered} | {status} |")
    return out + [""]


def _resume_hint(g: Group, counts: tuple[int | None, int]) -> str:
    planned, answered = counts
    crowd = " with the same `--crowd` file" if g.crowd_hash else ""
    return (f"The sealed `{g.condition}` run has answered {answered} of {planned} planned calls: finish it with "
            f"`run --condition {g.condition} --setup {g.setup} --sealed --resume {g.run_ids[0]}`{crowd}.")


def _first(groups: list[Group]) -> Group | None:
    return min(groups, key=lambda g: (g.first_date, g.run_ids[0]), default=None)


def _verdict_section(selected: list[Group], everything: list[Group], dataset: Dataset, sealed: list[str],
                     crowd_dir: Path, b: int) -> list[str]:
    out = ["## Verdict", ""]
    out += _completeness_table(selected, dataset, sealed, crowd_dir)
    rule = ("The verdict is read on the first sealed `crowd` run and the first sealed `direct` run (by date) of the "
            "same setup and prompt hash: `crowd` adds value if its sealed MAE is lower than `direct`'s and the 95% "
            "paired bootstrap interval of the difference (resampling products and the crowd's entities) "
            "excludes 0.")
    pairs = sorted({(g.fingerprint, g.prompt_hash) for g in selected if g.sealed and g.condition in ("crowd",
                                                                                                    "direct")},
                   key=str)
    if not pairs:
        return out + ["No verdict: these runs are development runs only. " + rule, ""]
    real = [c for c in dataset.cells if c.product_id in set(sealed)]
    for fp, ph in pairs:
        same = [g for g in everything if g.sealed and g.fingerprint == fp and g.prompt_hash == ph]
        crowd, direct = _first([g for g in same if g.condition == "crowd"]), _first(
            [g for g in same if g.condition == "direct"])
        name = (crowd or direct).setup
        if crowd is None or direct is None:
            missing = "crowd" if crowd is None else "direct"
            out += [f"No verdict for setup {name} (prompt hash `{ph}`): there is no sealed `{missing}` run of it "
                    "yet. " + rule, ""]
            continue
        entity_of = _entity_of(crowd_dir, crowd.crowd_hash)
        if entity_of is None:
            out += [f"No verdict for setup {name}: the crowd file `personas-{crowd.crowd_hash}.jsonl` is not in "
                    f"`{crowd_dir}`, so the entities cannot be resampled.", ""]
            continue
        unfinished = [(g, c) for g in (crowd, direct) for c in [_completeness(g, dataset, sealed, crowd_dir)]
                      if not _complete(c)]
        if unfinished:
            out += [f"Setup {name}, prompt hash `{ph}`. Read on {', '.join(crowd.run_ids)} (crowd) and "
                    f"{', '.join(direct.run_ids)} (direct).", "", "**Verdict incomplete — finish with --resume.** "
                    "The verdict is read only on complete sealed runs. "
                    + " ".join(_resume_hint(g, c) for g, c in unfinished), ""]
            continue
        direct_lines = [x for x in direct.lines if x.get("model_role") == "twitter"]
        s_crowd = stats.score_pricing(real, stats.sim_cells(crowd.lines, "crowd"), sealed)
        s_direct = stats.score_pricing(real, stats.sim_cells(direct_lines, "direct"), sealed)
        diff, low, high = stats.bootstrap_diff(real, crowd.lines, direct_lines, sealed, entity_of, b=b, seed=SEED)
        lower = s_crowd["mae"] is not None and s_direct["mae"] is not None and s_crowd["mae"] < s_direct["mae"]
        head = verdict_head(lower, diff, low, high)
        basic_low, basic_high = stats.basic_interval(diff, low, high)
        out += [f"Setup {name}, prompt hash `{ph}`. Read on {', '.join(crowd.run_ids)} (crowd) and "
                f"{', '.join(direct.run_ids)} (direct).", "", head, "",
                f"- Sealed MAE: crowd {_pts(s_crowd['mae'])} pts over {s_crowd['cells_used']} cells, direct "
                f"{_pts(s_direct['mae'])} pts over {s_direct['cells_used']} cells ({len(sealed)} products).",
                f"- Difference crowd − direct on the cells both answered: {_pts(diff, True)} pts, 95% interval "
                f"{_pts(low, True)} to {_pts(high, True)} ({b} paired bootstrap draws resampling products and "
                f"entities, seed {SEED}).",
                f"- For information only, not used for the verdict: the basic bootstrap interval is "
                f"{_pts(basic_low, True)} to {_pts(basic_high, True)}. The percentile interval above leans against "
                "the crowd, because only the crowd's side is resampled by entity and that extra spread raises its "
                "error in the draws.", ""]
        later = [g for g in selected if g.sealed and g.fingerprint == fp and g.prompt_hash == ph
                 and g not in (crowd, direct)]
        if later:
            out += ["Later sealed runs of this setup and prompt hash are for learning, not the verdict: "
                    + ", ".join(", ".join(g.run_ids) for g in later) + ".", ""]
    return out + [rule, ""]


def _experiments_part(groups: list[Group], dataset: Dataset) -> list[str]:
    out = ["### Experiments", "",
           "Development only, exploratory. Choice experiments compare the share choosing an option in the first half "
           "of the list (the first of two; for framing, the three \"favor program A\" options of six): framing is "
           "gain minus loss, absolute/relative is calculator minus jacket. Numeric experiments (anchoring, WTA/WTP) "
           "compare **medians, not means**: open-ended estimates and the open top bin (\"$5,000,000 or more\") make "
           "means unstable. Anchoring is high anchor minus low, WTA/WTP is WTA minus WTP. Size ratio is simulated "
           "over real effect.", ""]
    found = False
    for g in groups:
        if not any(x.get("experiment") for x in g.lines):
            continue
        found = True
        out += [f"{g.label} ({', '.join(g.run_ids)}):", "",
                "| Experiment | Effect | Real | Simulated | Direction matches | Size ratio | Simulated answers | "
                "Unreadable |", "|---|---|---:|---:|---|---:|---:|---:|"]
        for e in stats.experiment_effects(dataset, g.lines, g.condition):
            plus, minus = e["arms"]
            match = {True: "yes", False: "no", None: "n/a"}[e["direction_match"]]
            n = " / ".join(f"{arm} {e['n_sim'][arm]}" for arm in (plus, minus))
            out.append(f"| {e['id']} | {plus} − {minus} ({e['measure']}) | {_value(e['real'], e['kind'])} | "
                       f"{_value(e['sim'], e['kind'])} | {match} | {_num(e['size_ratio'])} | {n} | "
                       f"{e['unreadable']} |")
        out.append("")
    if not found:
        out += ["No experiment answers in these runs.", ""]
    return out


def _side_section(groups: list[Group], dataset: Dataset, dev: list[str], sealed: list[str], crowd_dir: Path,
                  b: int) -> list[str]:
    out = ["## Side results", "", "These answer side questions and do not decide the verdict.", "",
           "### faceless", ""]
    faceless = [g for g in groups if g.condition == "faceless"]
    if not faceless:
        out += ["No `faceless` runs in this report.", ""]
    for f in faceless:
        products = sealed if f.sealed else dev
        crowd = [g for g in groups if g.condition == "crowd" and (g.fingerprint, g.crowd_hash, g.prompt_hash,
                                                                  g.sealed) == (f.fingerprint, f.crowd_hash,
                                                                                f.prompt_hash, f.sealed)]
        if not crowd:
            out += [f"{f.label}: no `crowd` run of the same setup, crowd, prompt and products to compare with.", ""]
            continue
        entity_of = _entity_of(crowd_dir, f.crowd_hash)
        real = [c for c in dataset.cells if c.product_id in set(products)]
        diff, low, high = stats.bootstrap_diff(real, crowd[0].lines, f.lines, products, entity_of, b=b, seed=SEED)
        plain = ("the personas do better than a faceless crowd here" if crowd_adds_value(diff, low, high)
                 else "the personas do not clearly do better than a faceless crowd here")
        out += [f"{f.label}: crowd − faceless MAE {_pts(diff, True)} pts, 95% interval {_pts(low, True)} to "
                f"{_pts(high, True)} (resampling products{' and entities' if entity_of else ''}); {plain}.", ""]
    if any(g.condition == "direct" and any(x.get("model_role") != "twitter" for x in g.lines) for g in groups):
        out += ["### direct on the Reddit agent model", "", "See the `direct (reddit model)` rows under Pricing.", ""]
    out += _experiments_part(groups, dataset)
    out += _check_part(groups)
    return out + [""]


def _check_part(groups: list[Group]) -> list[str]:
    """The pipeline check: check-after and check-before groups of one (fingerprint, prompt hash) are scored
    together."""
    from .check import CONDITIONS, shift

    out = ["### Pipeline check", ""]
    pooled: dict[tuple, list[Group]] = defaultdict(list)
    for g in groups:
        if g.condition in CONDITIONS:
            pooled[(g.fingerprint, g.prompt_hash, g.sealed)].append(g)
    if not pooled:
        return out + ["No pipeline check results in this report."]
    for parts in pooled.values():
        s = shift([x for g in parts for x in g.lines])
        setup = "+".join(dict.fromkeys(name for g in parts for name in g.setups)) or "?"
        runs = ", ".join(sorted({r for g in parts for r in g.run_ids}))
        if not s["n_pairs"]:
            out += [f"check on {setup} ({runs}): no paired answers.", ""]
            continue
        out += [f"check on {setup} ({runs}): buy share after the rounds minus with no rounds "
                f"{_pts(s['diff'], True)} pts over {s['n_pairs']} paired answers (the same agents, one seeded price "
                f"each), 95% interval {_pts(s['low'], True)} to {_pts(s['high'], True)} (bootstrap over the pairs).",
                ""]
        if s["counts"]:
            out += [f"**The rounds move purchase answers: a shift of {_pts(s['diff'], True)} points.** The main "
                    "score was measured without the social discussion, and real runs may differ by about that much.",
                    ""]
        else:
            out += ["The shift does not count: it counts when its 95% interval excludes 0 and it is at least 5 "
                    "points.", ""]
    return out


def _unreadable_section(groups: list[Group]) -> list[str]:
    out = ["## Unreadable answers", "",
           "Per run group, one line per call (the last one when a call was retried). Unreadable answers are counted "
           "as missing; errors are calls that failed and have not been retried successfully.", "",
           "| Run group | Calls | ok | Unreadable | Errors | Unreadable rate |", "|---|---:|---:|---:|---:|---:|"]
    for g in groups:
        c = Counter(x.get("status") for x in g.lines)
        answered = c["ok"] + c["unreadable"]
        rate = c["unreadable"] / answered if answered else None
        out.append(f"| {g.label} | {len(g.lines)} | {c['ok']} | {c['unreadable']} | {c['error']} | {_pct(rate)} |")
    return out + [""]


# --- Entry point --------------------------------------------------------------------------------------------------


def build_report(run_ids: list[str], run_dir: Path, out_dir: Path, *, prepared_dir: Path = PREPARED_DIR,
                 crowd_dir: Path = CROWD_DIR, sealed_path: Path = SEALED_PATH, b: int = B) -> Path:
    """Write out_dir/<date>-<HHMMSS>-<setup>.md for the run groups of run_ids and return its path. A report never
    overwrites an earlier one: a name already taken gets -2, -3... after the time."""
    files = _read_run_dir(run_dir)
    unknown = [r for r in run_ids if r not in files]
    if unknown:
        raise FileNotFoundError(f"no run file for {', '.join(unknown)} in {run_dir}")
    if not run_ids:
        raise FileNotFoundError(f"no run files in {run_dir}")
    everything = _all_groups(files)
    keys = {_group_key(x) for r in run_ids for x in files[r]}
    selected = sorted((everything[k] for k in keys),
                      key=lambda g: (g.sealed, CONDITION_ORDER.get(g.condition, 9), g.setup, g.first_date))

    dataset = load_prepared(Path(prepared_dir))
    sealed = sorted(json.loads(Path(sealed_path).read_text(encoding="utf-8")))
    dev = sorted({p.id for p in dataset.products} - set(sealed))
    setups = sorted({s for g in selected for s in g.setups}) or ["unknown"]
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()

    lines = [f"# Twin-2K-500 benchmark: {', '.join(setups)}", "",
             f"Generated {today} from {', '.join(sorted(run_ids))}.", ""]
    lines += _setups_section(selected)
    lines += _crowd_section(selected, Path(crowd_dir))
    lines += _pricing_section(selected, dataset, dev, sealed, b)
    lines += _verdict_section(selected, list(everything.values()), dataset, sealed, Path(crowd_dir), b)
    lines += _side_section(selected, dataset, dev, sealed, Path(crowd_dir), b)
    lines += _unreadable_section(selected)
    lines += ["_What this means (owner):_", "", "", ATTRIBUTION, LICENCE_NOTE, ""]

    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stem, name, n = f"{today}-{now:%H%M%S}", _safe("+".join(setups)), 1
    path = out_dir / f"{stem}-{name}.md"
    while path.exists():
        n += 1
        path = out_dir / f"{stem}-{n}-{name}.md"
    path.write_text("\n".join(lines), encoding="utf-8")
    return path
