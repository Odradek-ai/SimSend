"""The Markdown report, from fake run files written with the runner's line fields. No model is called."""

import json
from dataclasses import replace
from pathlib import Path

import pytest

from bench.twin2k import layout
from bench.twin2k.__main__ import build_parser
from bench.twin2k.report import (ATTRIBUTION, LICENCE_NOTE, REAL_SAMPLE, build_report, crowd_adds_value,
                                 default_run_ids, verdict_head)

YES, NO = layout.YES_LABEL, layout.NO_LABEL
PRODUCTS = ["loop01", "loop02", "loop03", "loop04"]
SEALED = ["loop03", "loop04"]
DEV = ["loop01", "loop02"]
N_PERSONAS = 6
CROWD_HASH = "c0ffee00c0ffee00"
FRAMING_OPTIONS = ("I strongly favor program A", "I favor program A", "I slightly favor program A",
                   "I slightly favor program B", "I favor program B", "I strongly favor program B")

SECTIONS = ["## Setups, models and dates", "## The crowd", "## Pricing", "## Verdict", "## Side results",
            "## Unreadable answers", "_What this means (owner):_"]


def _cells_json() -> dict:
    products, cells = [], []
    for n, pid in enumerate(PRODUCTS, start=1):
        products.append({"id": pid, "name": f"Product {pid}", "regular_price": 2.0 * n, "category": "Snacks"})
        for i in range(11):
            yes = 9 - (i * 8) // 10
            cells.append({"product_id": pid, "price_index": i, "price": round(2.0 * n * 0.2 * i, 2), "wave": "w1_3",
                          "yes": yes, "no": 10 - yes})
            cells.append({"product_id": pid, "price_index": i, "price": round(2.0 * n * 0.2 * i, 2), "wave": "w4",
                          "yes": max(0, yes - 1), "no": 10 - max(0, yes - 1)})
    experiments = [{"id": "framing", "kind": "choice", "arms": [
        {"experiment": "framing", "condition": "gain", "question_text": "g", "options": list(FRAMING_OPTIONS),
         "counts": {o: (5 if k < 3 else 2) for k, o in enumerate(FRAMING_OPTIONS)}, "values": None},
        {"experiment": "framing", "condition": "loss", "question_text": "l", "options": list(FRAMING_OPTIONS),
         "counts": {o: (2 if k < 3 else 5) for k, o in enumerate(FRAMING_OPTIONS)}, "values": None},
    ]}]
    return {"products": products, "cells": cells, "experiments": experiments, "pricing_question": "q",
            "pricing_options": [YES, NO], "respondents_used": 10, "respondents_skipped": 0}


def _write_crowd(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / f"personas-{CROWD_HASH}.jsonl", "w") as fh:
        for pid in range(N_PERSONAS):
            fh.write(json.dumps({"persona_id": pid, "entity_uuid": f"e{pid % 3}", "entity_name": f"E{pid % 3}",
                                 "entity_type": "Shopper",
                                 "profile": {"age": 25 + 10 * pid, "gender": "female" if pid % 2 else "male",
                                             "country": "United States"}}) + "\n")
    meta = {"hash": CROWD_HASH, "n": N_PERSONAS, "rule_based_fallbacks": 1,
            "entities_kept": [{"uuid": f"e{k}", "name": f"E{k}", "type": "Shopper", "kind": "individual"}
                              for k in range(3)],
            "entities_dropped": [{"uuid": "x", "name": "Walmart", "type": "Company", "kind": "group"}]}
    (directory / f"personas-{CROWD_HASH}.meta.json").write_text(json.dumps(meta))


def _base(run_id, condition, sealed, returned="small-2501", requested="small-latest", setup="prod", date=None):
    return {"run_id": run_id, "condition": condition, "setup": setup, "fingerprint": f"fp-{setup}",
            "crowd_hash": None if condition == "direct" else CROWD_HASH, "prompt_hash": "ph1", "sealed": sealed,
            "model_role": "twitter", "requested_model": requested, "base_url": "https://api.invalid/v1",
            "returned_model": returned, "prompt_tokens": 1, "completion_tokens": 1,
            "date": date or f"2026-12-{17 if not sealed else 18}T10:00:00+00:00"}


def _sealed_keys(run_dir: Path, condition: str) -> list[str]:
    """The keys the runner plans for a sealed crowd-side run of the fixture crowd (env puts prepared/ and crowds/
    next to runs/)."""
    from bench.twin2k.crowd import load_crowd
    from bench.twin2k.runner import planned_keys
    from bench.twin2k.split import load_prepared

    ds = replace(load_prepared(run_dir.parent / "prepared"), experiments=[])
    rows = load_crowd(run_dir.parent / "crowds" / f"personas-{CROWD_HASH}.jsonl")
    return sorted(planned_keys(condition, ds, rows, SEALED))


def _write_run(run_dir: Path, run_id: str, condition: str, sealed: bool, **kw) -> None:
    products = SEALED if sealed else DEV
    lines = []
    if condition != "direct" and sealed:
        # As the runner plans them: 3 seeded prices per persona and product, one seeded platform per call.
        for key in _sealed_keys(run_dir, condition):
            pid, p, i = int(key.split(":")[0]), key.split(":")[1], int(key.split(":")[2])
            platform = key.split(":")[3] if condition == "crowd" else "twitter"
            yes = (pid + i) % 3 != 0
            lines.append({**_base(run_id, condition, sealed, **kw), "key": key, "persona_id": pid, "product_id": p,
                          "price_index": i, "price": 1.0, "experiment": None, "arm": None, "platform": platform,
                          "model_role": platform, "answer": YES if yes else NO, "raw": "x", "status": "ok"})
        lines[0] = {**lines[0], "answer": None, "status": "unreadable"}
    elif condition == "direct":
        for p in products:
            for i in range(11):
                lines.append({**_base(run_id, condition, sealed, **kw), "key": f"direct:{p}:{i}:twitter",
                              "persona_id": None, "product_id": p, "price_index": i, "price": 1.0,
                              "experiment": None, "arm": None, "platform": "twitter", "answer": 50.0, "raw": "50",
                              "status": "ok"})
    else:
        for pid in range(N_PERSONAS):
            for p in products:
                for i in range(11):
                    yes = (pid + i) % 3 != 0
                    lines.append({**_base(run_id, condition, sealed, **kw), "key": f"{pid}:{p}:{i}:twitter",
                                  "persona_id": pid, "product_id": p, "price_index": i, "price": 1.0,
                                  "experiment": None, "arm": None, "platform": "twitter",
                                  "answer": YES if yes else NO, "raw": "x", "status": "ok"})
            if not sealed:
                arm = "gain" if pid % 2 else "loss"
                lines.append({**_base(run_id, condition, sealed, **kw), "key": f"{pid}:exp:framing:{arm}:twitter",
                              "persona_id": pid, "product_id": None, "price_index": None, "price": None,
                              "experiment": "framing", "arm": arm, "platform": "twitter",
                              "answer": FRAMING_OPTIONS[0 if arm == "gain" else 5], "raw": "x", "status": "ok"})
        lines[0] = {**lines[0], "answer": None, "status": "unreadable"}
    run_dir.mkdir(parents=True, exist_ok=True)
    with open(run_dir / f"{run_id}.jsonl", "w") as fh:
        for line in lines:
            fh.write(json.dumps(line) + "\n")


@pytest.fixture
def env(tmp_path):
    prepared = tmp_path / "prepared"
    prepared.mkdir()
    (prepared / "cells.json").write_text(json.dumps(_cells_json()))
    sealed = tmp_path / "sealed.json"
    sealed.write_text(json.dumps(SEALED))
    _write_crowd(tmp_path / "crowds")
    return dict(run_dir=tmp_path / "runs", out_dir=tmp_path / "reports", prepared_dir=prepared,
                crowd_dir=tmp_path / "crowds", sealed_path=sealed)


def _report(env, run_ids) -> str:
    path = build_report(run_ids, env["run_dir"], env["out_dir"], prepared_dir=env["prepared_dir"],
                        crowd_dir=env["crowd_dir"], sealed_path=env["sealed_path"], b=50)
    assert path.parent == env["out_dir"]
    assert path.name.endswith("-prod.md")
    return path.read_text(encoding="utf-8")


def test_report_sections_and_attribution(env):
    _write_run(env["run_dir"], "20261217T100000Z-crowd", "crowd", False)
    _write_run(env["run_dir"], "20261217T110000Z-direct", "direct", False)
    text = _report(env, ["20261217T100000Z-crowd", "20261217T110000Z-direct"])
    for heading in SECTIONS:
        assert heading in text
    assert ATTRIBUTION in text
    assert ATTRIBUTION == ("Data: Twin-2K-500 (Toubia et al., 2025), Hugging Face LLM-Digital-Twin/Twin-2K-500, "
                           "licensed CC BY 4.0.")
    assert REAL_SAMPLE in text
    # development only: no verdict
    verdict = text.split("## Verdict")[1].split("\n## ")[0]
    assert "No verdict" in verdict
    assert "**Verdict:" not in text
    # crowd section: entities and demographics from the persona rows
    assert "Walmart" in text and "rule-based" in text
    assert "18-29" in text and "female" in text
    # reference lines and the experiment note
    assert "Retest" in text and "Sample floor" in text
    assert "median" in text.lower()
    assert "framing" in text
    assert LICENCE_NOTE == ("Licence: https://creativecommons.org/licenses/by/4.0/. Shares computed from the raw "
                            "survey answers; question wording as in the dataset.")
    assert text.rstrip().endswith(ATTRIBUTION + "\n" + LICENCE_NOTE)


def test_a_second_report_does_not_overwrite_the_first(env):
    import re
    _write_run(env["run_dir"], "20261217T100000Z-crowd", "crowd", False)
    first = build_report(["20261217T100000Z-crowd"], env["run_dir"], env["out_dir"], prepared_dir=env["prepared_dir"],
                         crowd_dir=env["crowd_dir"], sealed_path=env["sealed_path"], b=20)
    second = build_report(["20261217T100000Z-crowd"], env["run_dir"], env["out_dir"],
                          prepared_dir=env["prepared_dir"], crowd_dir=env["crowd_dir"],
                          sealed_path=env["sealed_path"], b=20)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}-\d{6}-prod\.md", first.name)
    assert first != second and first.exists() and second.exists()


def _floor_column(text: str, label: str) -> float:
    table = text.split("### Development products")[1].split("\n\n- ")[0]
    row = next(r for r in table.splitlines() if r.startswith(f"| {label} |"))
    return float(row.split("|")[4])


def test_direct_floor_counts_real_side_noise_and_is_below_the_crowd_floor(env):
    _write_run(env["run_dir"], "20261217T100000Z-crowd", "crowd", False)
    _write_run(env["run_dir"], "20261217T110000Z-direct", "direct", False)
    text = _report(env, ["20261217T100000Z-crowd", "20261217T110000Z-direct"])
    direct, crowd = _floor_column(text, "direct"), _floor_column(text, "crowd")
    assert 0 < direct < crowd
    assert "n/a (one estimate per cell)" not in text
    assert "The crowd's floor is higher because the crowd is itself a sample" in text


def test_report_flags_model_name_change(env):
    _write_run(env["run_dir"], "20261217T100000Z-crowd", "crowd", False, returned="small-2501")
    _write_run(env["run_dir"], "20261218T100000Z-direct", "direct", False, returned="small-2503")
    text = _report(env, ["20261217T100000Z-crowd", "20261218T100000Z-direct"])
    assert "**Flag:**" in text
    assert "small-2501" in text and "small-2503" in text


def test_report_no_flag_when_names_match(env):
    _write_run(env["run_dir"], "20261217T100000Z-crowd", "crowd", False, returned="small-latest")
    text = _report(env, ["20261217T100000Z-crowd"])
    assert "**Flag:**" not in text


def test_report_verdict_for_sealed_pair(env):
    _write_run(env["run_dir"], "20261218T100000Z-crowd-sealed", "crowd", True)
    _write_run(env["run_dir"], "20261218T110000Z-direct-sealed", "direct", True)
    text = _report(env, ["20261218T100000Z-crowd-sealed", "20261218T110000Z-direct-sealed"])
    verdict = text.split("## Verdict")[1].split("\n## ")[0]
    assert "No verdict" not in verdict
    assert "**Verdict: crowd adds value" in verdict or "**Verdict: crowd does not add value" in verdict
    assert "95%" in verdict
    assert "20261218T100000Z-crowd-sealed" in verdict and "20261218T110000Z-direct-sealed" in verdict
    assert "basic bootstrap interval" in verdict and "not used for the verdict" in verdict


def _drop_lines(run_dir: Path, run_id: str, keep: int, error: int = 0) -> None:
    """As if the run had been stopped: keep the first `keep` lines, and turn the first `error` of them into
    errors."""
    path = run_dir / f"{run_id}.jsonl"
    lines = [json.loads(x) for x in path.read_text().splitlines()][:keep]
    for x in lines[:error]:
        x.update(status="error", answer=None, error="timeout")
    path.write_text("".join(json.dumps(x) + "\n" for x in lines))


def test_report_shows_planned_against_answered_for_sealed_runs(env):
    _write_run(env["run_dir"], "20261218T100000Z-crowd-sealed", "crowd", True)
    _write_run(env["run_dir"], "20261218T110000Z-direct-sealed", "direct", True)
    text = _report(env, ["20261218T100000Z-crowd-sealed", "20261218T110000Z-direct-sealed"])
    verdict = text.split("## Verdict")[1].split("\n## ")[0]
    planned = N_PERSONAS * len(SEALED) * 3
    assert f"| crowd sealed on prod | 20261218T100000Z-crowd-sealed | {planned} | {planned} | complete |" in verdict
    assert f"| direct sealed on prod | 20261218T110000Z-direct-sealed | {len(SEALED) * 11} | {len(SEALED) * 11} | " \
           "complete |" in verdict
    assert "**Verdict: crowd" in verdict and "incomplete" not in verdict.lower()


@pytest.mark.parametrize("keep, error", [(20, 0), (36, 3)])
def test_incomplete_sealed_run_gets_no_verdict(env, keep, error):
    _write_run(env["run_dir"], "20261218T100000Z-crowd-sealed", "crowd", True)
    _write_run(env["run_dir"], "20261218T110000Z-direct-sealed", "direct", True)
    _drop_lines(env["run_dir"], "20261218T100000Z-crowd-sealed", keep, error)
    text = _report(env, ["20261218T100000Z-crowd-sealed", "20261218T110000Z-direct-sealed"])
    verdict = text.split("## Verdict")[1].split("\n## ")[0]
    planned = N_PERSONAS * len(SEALED) * 3
    assert f"| crowd sealed on prod | 20261218T100000Z-crowd-sealed | {planned} | {keep - error} | " \
           "**incomplete** |" in verdict
    assert "**Verdict incomplete — finish with --resume.**" in verdict
    assert "--resume 20261218T100000Z-crowd-sealed" in verdict
    assert "**Verdict:" not in text and "Difference crowd" not in verdict


def test_incomplete_direct_run_also_stops_the_verdict(env):
    _write_run(env["run_dir"], "20261218T100000Z-crowd-sealed", "crowd", True)
    _write_run(env["run_dir"], "20261218T110000Z-direct-sealed", "direct", True)
    _drop_lines(env["run_dir"], "20261218T110000Z-direct-sealed", 10)
    text = _report(env, ["20261218T100000Z-crowd-sealed", "20261218T110000Z-direct-sealed"])
    verdict = text.split("## Verdict")[1].split("\n## ")[0]
    assert "**Verdict incomplete — finish with --resume.**" in verdict
    assert "--resume 20261218T110000Z-direct-sealed" in verdict and "**Verdict:" not in text


def test_report_pools_lines_of_the_same_run_group(env):
    """A crowd run finished by a later run of the same condition, setup, crowd and prompt: both files count, and a
    key retried later counts once (its last line)."""
    run_dir = env["run_dir"]
    _write_run(run_dir, "20261217T100000Z-crowd", "crowd", False)
    first = (run_dir / "20261217T100000Z-crowd.jsonl").read_text().splitlines()
    keep, rest = first[:30], first[30:]
    errored = [json.dumps({**json.loads(x), "status": "error", "answer": None}) for x in rest[:5]]
    (run_dir / "20261217T100000Z-crowd.jsonl").write_text("\n".join(keep + errored) + "\n")
    later = [json.dumps({**json.loads(x), "run_id": "20261217T120000Z-crowd"}) for x in rest]
    (run_dir / "20261217T120000Z-crowd.jsonl").write_text("\n".join(later) + "\n")
    text = _report(env, ["20261217T120000Z-crowd"])
    assert "20261217T100000Z-crowd" in text  # the earlier file is named as part of the group
    unreadable = text.split("## Unreadable answers")[1]
    assert f"| {len(first)} |" in unreadable  # every key once
    assert "| 0 |" in unreadable  # no error left: the retried keys' last lines are ok


def test_default_run_ids_latest_per_condition_and_sealed(env):
    for run_id, cond, sealed in [("20261217T100000Z-crowd", "crowd", False), ("20261217T120000Z-crowd", "crowd", False),
                                 ("20261218T100000Z-crowd-sealed", "crowd", True),
                                 ("20261217T110000Z-direct", "direct", False)]:
        _write_run(env["run_dir"], run_id, cond, sealed)
    assert default_run_ids(env["run_dir"]) == ["20261217T110000Z-direct", "20261217T120000Z-crowd",
                                               "20261218T100000Z-crowd-sealed"]


def test_report_subcommand_parses():
    args = build_parser().parse_args(["report", "--run", "a", "--run", "b"])
    assert args.run == ["a", "b"]
    assert args.out_dir == "bench/data/twin2k/reports"
    args = build_parser().parse_args(["report"])
    assert args.run is None


def test_verdict_rule():
    assert crowd_adds_value(-0.05, -0.08, -0.01) is True
    assert crowd_adds_value(-0.05, -0.08, 0.01) is False  # interval includes 0
    assert crowd_adds_value(0.05, 0.01, 0.08) is False  # crowd worse, interval excludes 0
    assert crowd_adds_value(-0.05, -0.08, 0.0) is False  # touching 0 does not exclude it


def test_verdict_head_messages():
    assert verdict_head(True, -0.05, -0.08, -0.01) == "**Verdict: crowd adds value.**"
    assert "Its MAE is not lower" in verdict_head(False, -0.05, -0.08, -0.01)
    # Lower over its own cells, but not on the cells both answered: its own message, not "not lower".
    paired_worse = verdict_head(True, 0.01, -0.02, 0.04)
    assert "does not add value" in paired_worse
    assert "Its MAE is not lower" not in paired_worse
    assert "different cells" in paired_worse
    assert "could be noise" in verdict_head(True, -0.05, -0.08, 0.01)
