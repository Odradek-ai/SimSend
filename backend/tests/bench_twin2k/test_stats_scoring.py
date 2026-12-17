"""Scoring: simulated cells from run lines, the pricing score, the paired bootstrap and the experiment effects."""

import pytest

from bench.twin2k import layout
from bench.twin2k.data import Arm, Cell, Dataset, Experiment
from bench.twin2k.stats import basic_interval, bootstrap_diff, experiment_effects, final_lines, score_pricing, sim_cells

YES, NO = layout.YES_LABEL, layout.NO_LABEL


def _line(condition="crowd", persona_id=0, product_id="A", price_index=0, answer=YES, status="ok", key=None,
          experiment=None, arm=None, model_role="twitter", **kw):
    line = {
        "run_id": "r1", "condition": condition, "setup": "s", "fingerprint": "fp", "crowd_hash": "ch",
        "prompt_hash": "ph", "sealed": False,
        "key": key or f"{persona_id}:{product_id}:{price_index}:{experiment}:{arm}:{model_role}",
        "persona_id": persona_id, "product_id": product_id, "price_index": price_index, "price": 1.0,
        "experiment": experiment, "arm": arm, "platform": model_role, "model_role": model_role,
        "requested_model": "m", "base_url": "http://x.invalid", "returned_model": "m", "answer": answer,
        "raw": str(answer), "prompt_tokens": None, "completion_tokens": None, "date": "2026-12-17T10:00:00+00:00",
        "status": status,
    }
    line.update(kw)
    return line


def _crowd_lines(product, index, yes, no, unreadable=0, start=0):
    """yes + no + unreadable answers from distinct personas to one cell."""
    out, pid = [], start
    for answer, n, status in ((YES, yes, "ok"), (NO, no, "ok"), (None, unreadable, "unreadable")):
        for _ in range(n):
            out.append(_line(persona_id=pid, product_id=product, price_index=index, answer=answer, status=status))
            pid += 1
    return out


def _direct_line(product, index, percent):
    return _line(condition="direct", persona_id=None, product_id=product, price_index=index, answer=percent,
                 key=f"direct:{product}:{index}:twitter")


# --- Final lines and simulated cells ------------------------------------------------------------------------------


def test_last_line_per_key_counts():
    err = _line(status="error", answer=None, key="k1")
    ok = _line(answer=YES, key="k1")
    assert final_lines([err, ok]) == [ok]
    assert sim_cells([err, ok], "crowd") == {("A", 0): (1, 0, 0)}
    # Same key in a different condition or prompt hash is a different call.
    other = _line(answer=NO, key="k1", prompt_hash="other")
    assert len(final_lines([err, ok, other])) == 2


def test_sim_cells_counts_yes_no_unreadable_and_ignores_errors_and_experiments():
    lines = _crowd_lines("A", 3, yes=2, no=1, unreadable=1)
    lines.append(_line(persona_id=9, product_id="A", price_index=3, status="error", answer=None))
    lines.append(_line(persona_id=9, product_id=None, price_index=None, experiment="framing", arm="gain",
                       answer="I strongly favor program A"))
    lines.append(_line(condition="faceless", persona_id=1, product_id="A", price_index=3, answer=YES))
    assert sim_cells(lines, "crowd") == {("A", 3): (2, 1, 1)}


def test_sim_cells_direct_is_mean_percent():
    lines = [_direct_line("A", 0, 30.0), _direct_line("A", 1, 80.0),
             _line(condition="direct", persona_id=None, product_id="A", price_index=2, answer=None,
                   status="unreadable", key="direct:A:2:twitter")]
    cells = sim_cells(lines, "direct")
    yes, no, unread = cells[("A", 0)]
    assert yes / (yes + no) == pytest.approx(0.3)
    assert cells[("A", 1)][0] == pytest.approx(0.8)
    assert cells[("A", 2)] == (0, 0, 1)


# --- Pricing score ------------------------------------------------------------------------------------------------


def _two_product_fixture():
    # Real shares: A 0.8 / 0.5 / 0.2 at index 0 / 5 / 10; B 0.6 / 0.5 / 0.4.
    real = [Cell("A", 0, 0.0, "w1_3", 8, 2), Cell("A", 5, 1.0, "w1_3", 5, 5), Cell("A", 10, 2.0, "w1_3", 2, 8),
            Cell("B", 0, 0.0, "w1_3", 6, 4), Cell("B", 5, 3.0, "w1_3", 5, 5), Cell("B", 10, 6.0, "w1_3", 4, 6),
            # wave 4 cells must be ignored by the score (ruling: real shares are wave 1-3 only)
            Cell("A", 0, 0.0, "w4", 0, 10), Cell("B", 5, 3.0, "w4", 10, 0)]
    # Simulated shares: A 0.9 / 0.5 / 0.1; B 0.7 / 0.4 / 0.5.
    sim = {("A", 0): (9, 1, 0), ("A", 5): (5, 5, 0), ("A", 10): (1, 9, 0),
           ("B", 0): (7, 3, 0), ("B", 5): (4, 6, 0), ("B", 10): (5, 5, 0)}
    return real, sim


def test_score_pricing_known_values():
    real, sim = _two_product_fixture()
    s = score_pricing(real, sim, ["A", "B"])
    # Errors: A 0.1, 0.0, 0.1; B 0.1, 0.1, 0.1 -> MAE 0.5 / 6.
    assert s["mae"] == pytest.approx(0.5 / 6)
    # sim - real: A +0.1, 0, -0.1; B +0.1, -0.1, +0.1 -> 0.1 / 6.
    assert s["bias"] == pytest.approx(0.1 / 6)
    # Slopes on price fraction x = 0, 1, 2: real A -0.3, B -0.1 (mean -0.2); sim A -0.4, B -0.1 (mean -0.25).
    assert s["slope_ratio"] == pytest.approx(1.25)
    # Correlation: A exactly 1; B = 0.02 / sqrt(0.02 * 0.046667) = 0.65465.
    assert s["mean_curve_corr"] == pytest.approx((1 + 0.654654) / 2, abs=1e-5)
    assert s["cells_used"] == 6
    assert s["cells_skipped"] == 0
    assert s["unreadable_rate"] == 0


def test_cells_without_answers_skipped_and_counted():
    real, sim = _two_product_fixture()
    real.append(Cell("A", 3, 0.6, "w1_3", 0, 0))  # no real answers
    sim[("A", 3)] = (3, 3, 0)
    real.append(Cell("B", 7, 4.2, "w1_3", 3, 7))  # no simulated answers at all
    sim[("B", 2)] = (0, 0, 2)  # only unreadable answers; and no real cell
    sim[("C", 0)] = (5, 5, 0)  # a product not scored
    s = score_pricing(real, sim, ["A", "B"])
    assert s["cells_used"] == 6
    assert s["cells_skipped"] == 3
    assert s["mae"] == pytest.approx(0.5 / 6)
    assert s["unreadable_rate"] == pytest.approx(2 / (60 + 6 + 2))


# --- Paired bootstrap ---------------------------------------------------------------------------------------------


PRODUCTS = [f"P{i}" for i in range(8)]


def _real_flat(share_yes=5, n=10, products=PRODUCTS, indices=(0, 5, 10)):
    return [Cell(p, i, float(i), "w1_3", share_yes, n - share_yes) for p in products for i in indices]


def test_bootstrap_diff_identical_sides_centres_on_zero():
    real = _real_flat()
    lines = []
    for k, p in enumerate(PRODUCTS):
        for i in (0, 5, 10):
            lines += _crowd_lines(p, i, yes=3 + k % 3, no=7 - k % 3)
    diff, low, high = bootstrap_diff(real, lines, list(lines), PRODUCTS, None, b=200)
    assert diff == 0
    assert low <= 0 <= high
    assert low == pytest.approx(0) and high == pytest.approx(0)


def test_bootstrap_diff_clear_difference_excludes_zero():
    real = _real_flat(share_yes=2)
    crowd, direct = [], []
    for k, p in enumerate(PRODUCTS):
        for i in (0, 5, 10):
            crowd += _crowd_lines(p, i, yes=2 + k % 2, no=8 - k % 2)  # 0.2 or 0.3: close to real 0.2
            direct.append(_direct_line(p, i, 85.0 + k))  # far off
    diff, low, high = bootstrap_diff(real, crowd, direct, PRODUCTS, None, b=500)
    assert diff == pytest.approx(0.05 - (0.885 - 0.2), abs=1e-9)  # MAE(crowd) - MAE(direct)
    assert low < high < 0


def test_bootstrap_diff_is_seeded():
    real = _real_flat(share_yes=2)
    crowd = [x for k, p in enumerate(PRODUCTS) for i in (0, 5) for x in _crowd_lines(p, i, 2 + k % 3, 8 - k % 3)]
    direct = [_direct_line(p, i, 20.0 + 3 * k) for k, p in enumerate(PRODUCTS) for i in (0, 5)]
    assert bootstrap_diff(real, crowd, direct, PRODUCTS, None, b=300) == \
        bootstrap_diff(real, crowd, direct, PRODUCTS, None, b=300)


def test_entity_resampling_widens_interval():
    real = _real_flat()  # real share 0.5 everywhere
    entity_of, crowd = {}, []
    pid = 0
    for e in range(6):
        for _ in range(3):  # 3 personas per entity, all answering like their entity
            entity_of[pid] = f"e{e}"
            for p in PRODUCTS:
                for i in (0, 5, 10):
                    crowd.append(_line(persona_id=pid, product_id=p, price_index=i, answer=YES if e < 3 else NO))
            pid += 1
    direct = [_direct_line(p, i, 40.0 + 2 * k) for k, p in enumerate(PRODUCTS) for i in (0, 5, 10)]
    _, low0, high0 = bootstrap_diff(real, crowd, direct, PRODUCTS, None, b=400)
    diff, low1, high1 = bootstrap_diff(real, crowd, direct, PRODUCTS, entity_of, b=400)
    assert high1 - low1 >= high0 - low0
    assert high1 - low1 > 0.05  # entity draws move the crowd's share well away from 0.5
    assert low1 <= diff <= high1


def test_entity_resampling_needs_every_persona_mapped():
    real = _real_flat()
    crowd = _crowd_lines("P0", 0, 1, 1)
    direct = [_direct_line("P0", 0, 50.0)]
    with pytest.raises(ValueError, match="entity"):
        bootstrap_diff(real, crowd, direct, ["P0"], {0: "e0"}, b=10)


# --- Experiments --------------------------------------------------------------------------------------------------


FRAMING_OPTIONS = ("I strongly favor program A", "I favor program A", "I slightly favor program A",
                   "I slightly favor program B", "I favor program B", "I strongly favor program B")
WTA_OPTIONS = ("$10", "$1,000", "$5,000,000 or more")


def _experiment_dataset():
    framing = Experiment("framing", "choice", (
        Arm("framing", "gain", "gain text", FRAMING_OPTIONS,
            {FRAMING_OPTIONS[0]: 30, FRAMING_OPTIONS[2]: 30, FRAMING_OPTIONS[3]: 20, FRAMING_OPTIONS[5]: 20}, None),
        Arm("framing", "loss", "loss text", FRAMING_OPTIONS,
            {FRAMING_OPTIONS[1]: 40, FRAMING_OPTIONS[4]: 60}, None),
    ))
    anchoring = Experiment("anchoring_redwood", "numeric", (
        Arm("anchoring_redwood", "low", "low", (), None, (50.0, 60.0, 70.0)),
        Arm("anchoring_redwood", "high", "high", (), None, (500.0, 600.0, 2000.0)),
    ))
    wta = Experiment("wta_wtp", "numeric", (
        Arm("wta_wtp", "wtp", "wtp", WTA_OPTIONS, None, (10.0, 1000.0, 1000.0)),
        Arm("wta_wtp", "wta", "wta", WTA_OPTIONS, None, (1000.0, 5_000_000.0, 5_000_000.0)),
    ))
    return Dataset([], [], [framing, anchoring, wta], "", (YES, NO))


def _exp_line(pid, experiment, arm, answer, status="ok"):
    return _line(persona_id=pid, product_id=None, price_index=None, experiment=experiment, arm=arm, answer=answer,
                 status=status)


def test_experiment_effect_direction():
    ds = _experiment_dataset()
    lines = []
    # framing: gain arm 3 of 4 favour A, loss arm 1 of 4 -> sim effect 0.5 (real: 0.6 - 0.4 = 0.2).
    for pid, opt in enumerate([0, 1, 2, 5]):
        lines.append(_exp_line(pid, "framing", "gain", FRAMING_OPTIONS[opt]))
    for pid, opt in enumerate([2, 3, 4, 5], start=10):
        lines.append(_exp_line(pid, "framing", "loss", FRAMING_OPTIONS[opt]))
    lines.append(_exp_line(99, "framing", "loss", None, status="unreadable"))
    # anchoring: medians low 100, high 90 -> sim effect -10, against the real +540 (600 - 60). A mean would be
    # positive (the 1e9 outlier); the median is not moved by it.
    for pid, v in enumerate([80.0, 100.0, 1e9], start=20):
        lines.append(_exp_line(pid, "anchoring_redwood", "low", v))
    for pid, v in enumerate([85.0, 90.0, 95.0], start=30):
        lines.append(_exp_line(pid, "anchoring_redwood", "high", v))
    # wta_wtp: answers are option labels; medians wta $1,000, wtp $10 -> +990 (real: 5,000,000 - 1,000).
    for pid, v in enumerate(["$10", "$10", "$1,000"], start=40):
        lines.append(_exp_line(pid, "wta_wtp", "wtp", v))
    for pid, v in enumerate(["$1,000", "$1,000", "$5,000,000 or more"], start=50):
        lines.append(_exp_line(pid, "wta_wtp", "wta", v))

    effects = {e["id"]: e for e in experiment_effects(ds, lines, "crowd")}
    f = effects["framing"]
    assert f["real"] == pytest.approx(0.2)
    assert f["sim"] == pytest.approx(0.5)
    assert f["direction_match"] is True
    assert f["size_ratio"] == pytest.approx(2.5)
    assert f["unreadable"] == 1
    a = effects["anchoring_redwood"]
    assert a["real"] == pytest.approx(540.0)
    assert a["sim"] == pytest.approx(-10.0)
    assert a["direction_match"] is False
    assert a["size_ratio"] == pytest.approx(-10 / 540)
    w = effects["wta_wtp"]
    assert w["real"] == pytest.approx(5_000_000 - 1000)
    assert w["sim"] == pytest.approx(990.0)
    assert w["direction_match"] is True


def test_experiment_effect_missing_simulated_arm():
    ds = _experiment_dataset()
    lines = [_exp_line(1, "framing", "gain", FRAMING_OPTIONS[0])]
    f = {e["id"]: e for e in experiment_effects(ds, lines, "crowd")}["framing"]
    assert f["sim"] is None and f["direction_match"] is None and f["size_ratio"] is None


def test_basic_interval_hand_case():
    # Two products, one cell each; two entities. Done by hand with the same seed (see the task 7 report): the five
    # draws are 0.25, 0.8, 0.25, 0.8, 0.25, so the percentile interval is (0.25, 0.8) around diff 0.25, and the
    # basic interval is (2 * 0.25 - 0.8, 2 * 0.25 - 0.25) = (-0.3, 0.25).
    real = [Cell("A", 0, 0.0, "w1_3", 5, 5), Cell("B", 0, 0.0, "w1_3", 2, 8)]
    crowd = [_line(persona_id=0, product_id="A", answer=YES), _line(persona_id=1, product_id="A", answer=NO),
             _line(persona_id=0, product_id="B", answer=YES), _line(persona_id=1, product_id="B", answer=YES)]
    direct = [_direct_line("A", 0, 80.0), _direct_line("B", 0, 20.0)]
    diff, low, high = bootstrap_diff(real, crowd, direct, ["A", "B"], {0: "e0", 1: "e1"}, b=5)
    assert (diff, low, high) == pytest.approx((0.25, 0.25, 0.8))
    assert basic_interval(diff, low, high) == pytest.approx((-0.3, 0.25))
