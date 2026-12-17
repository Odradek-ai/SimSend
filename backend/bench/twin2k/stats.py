"""The pricing score and its reference points (plain MAE, the human retest ceiling, the sampling-noise floor), the
paired bootstrap behind the verdict, and the experiment effects.

Shares are fractions (0..1) here; the report prints them as percentage points. Real shares for scoring are the
wave 1-3 cells only; wave 4 is only for the retest.
"""

import random
from collections import Counter, defaultdict
from statistics import fmean, median

from . import layout
from .data import Cell, Dataset, Experiment, _amount

SCORE_WAVE = "w1_3"
PRICE_STEP = 0.2  # price fraction per price index: 0.0 (free) .. 2.0 (twice the regular price)
ANSWERED = ("ok", "unreadable")


def mae(pairs: list[tuple[float, float]]) -> float:
    """Mean absolute error of (a, b) pairs."""
    return fmean(abs(a - b) for a, b in pairs)


def retest_mae(cells: list[Cell]) -> float | None:
    """How far the same people's wave 1-3 and wave 4 yes shares are apart, over matching cells.
    None when the survey did not repeat the pricing questions in wave 4."""
    if not layout.PRICING_IN_WAVE4:
        return None
    by_wave: dict[str, dict[tuple[str, int], float]] = {"w1_3": {}, "w4": {}}
    for c in cells:
        if c.wave in by_wave and c.share is not None:
            by_wave[c.wave][(c.product_id, c.price_index)] = c.share
    pairs = [(s, by_wave["w4"][k]) for k, s in by_wave["w1_3"].items() if k in by_wave["w4"]]
    return mae(pairs) if pairs else None


def _binomial(rng: random.Random, n: int, p: float) -> int:
    return sum(rng.random() < p for _ in range(n))


def sample_floor(real: list[Cell], n_sim_per_cell: dict[tuple[str, int], int], b: int = 2000,
                 seed: int = 20261217) -> float:
    """The MAE two perfect samplers would still show: a simulated crowd of n_sim answers per cell against the
    real n_real answers, both drawn from the real share p. Mean over cells, then over b draws. Only wave 1-3 cells
    are used, as in the score: wave 4 cells passed in are ignored."""
    rng = random.Random(seed)
    usable = [(c, n_sim_per_cell[(c.product_id, c.price_index)]) for c in real
              if c.wave == SCORE_WAVE and c.share is not None and (c.product_id, c.price_index) in n_sim_per_cell]
    if not usable:
        raise ValueError("no cells with both a real share and a simulated sample size")
    totals = []
    for _ in range(b):
        errs = []
        for c, n_sim in usable:
            p, n_real = c.share, c.yes + c.no
            errs.append(abs(_binomial(rng, n_sim, p) / n_sim - _binomial(rng, n_real, p) / n_real))
        totals.append(fmean(errs))
    return fmean(totals)


def real_floor(real: list[Cell], cells, b: int = 2000, seed: int = 20261217) -> float:
    """The floor for a condition that gives one estimate per cell and draws no sample (`direct`): only the real
    side's sampling noise, the expected |p_real_hat - p| with n_real answers drawn from the real share p. Mean over
    the given (product_id, price_index) cells, then over b draws, as sample_floor. Wave 1-3 cells only."""
    rng = random.Random(seed)
    wanted = set(cells)
    usable = [c for c in real if c.wave == SCORE_WAVE and c.share is not None and (c.product_id, c.price_index)
              in wanted]
    if not usable:
        raise ValueError("no cells with a real share among the given cells")
    totals = []
    for _ in range(b):
        totals.append(fmean(abs(_binomial(rng, c.yes + c.no, c.share) / (c.yes + c.no) - c.share)
                            for c in usable))
    return fmean(totals)


# --- Run lines ----------------------------------------------------------------------------------------------------


def _line_key(x: dict) -> tuple:
    key = x.get("key")
    if key is None:  # older or hand-made lines: build one from the call's fields
        key = tuple(x.get(f) for f in ("persona_id", "product_id", "price_index", "experiment", "arm",
                                       "model_role"))
    return (x.get("condition"), x.get("fingerprint"), x.get("crowd_hash"), x.get("prompt_hash"), key)


def final_lines(lines: list[dict]) -> list[dict]:
    """One line per call: across run files of the same (condition, fingerprint, crowd hash, prompt hash), the last
    line per key counts, since a resumed run appends an `ok` line after the `error` line it retried. Pass lines in
    file order (run files sorted by name, which starts with the run's UTC time)."""
    last: dict[tuple, dict] = {}
    for x in lines:
        last[_line_key(x)] = x
    return list(last.values())


def sim_cells(lines: list[dict], condition: str,
              weights: dict[int, int] | None = None) -> dict[tuple[str, int], tuple[float, float, int]]:
    """Per (product_id, price_index): (yes, no, unreadable) of one condition's final pricing lines.

    `direct` gives a percentage per call, not yes/no: each readable answer p adds p/100 to yes and 1 - p/100 to
    no, so yes / (yes + no) is the mean percentage and yes + no the number of readable answers.
    `weights` (persona_id -> weight) counts each persona's answers that many times; personas not in it count 0.
    Lines with status `error` are left out: they are failed calls, not answers.
    """
    out: dict[tuple[str, int], list] = defaultdict(lambda: [0, 0, 0])
    for x in final_lines(lines):
        if x.get("condition") != condition or x.get("product_id") is None or x.get("experiment") is not None:
            continue
        status = x.get("status")
        if status not in ANSWERED:
            continue
        w = 1 if weights is None else weights.get(x.get("persona_id"), 0)
        if w == 0:
            continue
        cell = out[(x["product_id"], x["price_index"])]
        answer = x.get("answer")
        if status == "unreadable" or answer is None:
            cell[2] += w
        elif condition == "direct":
            p = float(answer) / 100
            cell[0] += w * p
            cell[1] += w * (1 - p)
        elif answer == layout.YES_LABEL:
            cell[0] += w
        elif answer == layout.NO_LABEL:
            cell[1] += w
        else:
            cell[2] += w
    return {k: tuple(v) for k, v in out.items()}


# --- Pricing score ------------------------------------------------------------------------------------------------


def real_shares(real: list[Cell]) -> dict[tuple[str, int], float]:
    """Wave 1-3 share per cell, for cells with at least one real answer."""
    return {(c.product_id, c.price_index): c.share for c in real if c.wave == SCORE_WAVE and c.share is not None}


def _sim_shares(sim: dict) -> dict[tuple[str, int], float]:
    return {k: v[0] / (v[0] + v[1]) for k, v in sim.items() if v[0] + v[1] > 0}


def _slope(xs: list[float], ys: list[float]) -> float | None:
    """Least-squares slope of ys on xs; None with fewer than two distinct xs."""
    mx, my = fmean(xs), fmean(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx


def _pearson(xs: list[float], ys: list[float]) -> float | None:
    """Pearson correlation; None with fewer than three points or a flat series."""
    if len(xs) < 3:
        return None
    mx, my = fmean(xs), fmean(ys)
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx == 0 or syy == 0:
        return None
    return sxy / (sxx * syy) ** 0.5


def _product_points(product: str, real_s: dict, sim_s: dict) -> list[tuple[int, float, float]]:
    """(price_index, real share, simulated share) for one product's cells that have both."""
    indices = sorted({i for (p, i) in real_s if p == product} & {i for (p, i) in sim_s if p == product})
    return [(i, real_s[(product, i)], sim_s[(product, i)]) for i in indices]


def score_pricing(real: list[Cell], sim: dict, products: list[str]) -> dict:
    """How close the simulated shares are to the real ones on the given products.

    - mae: mean |sim - real| over cells with both a real and a simulated share;
    - bias: mean (sim - real) over the same cells;
    - slope_ratio: per product, the least-squares slope of share on price fraction (0.0..2.0); the ratio of the
      mean simulated slope to the mean real slope (1 = as price-sensitive as real people). None if undefined;
    - mean_curve_corr: per product, Pearson over its price points, then averaged over products where defined
      (three or more points, neither curve flat); `curve_corr_products` says how many;
    - cells_used, cells_skipped: cells of these products with a real or a simulated entry, split by whether
      both sides have answers;
    - unreadable_rate: unreadable / all simulated answers on these products (None without any).
    """
    products = list(dict.fromkeys(products))
    wanted = set(products)
    real_s = {k: v for k, v in real_shares(real).items() if k[0] in wanted}
    sim_s = {k: v for k, v in _sim_shares(sim).items() if k[0] in wanted}
    seen = {(c.product_id, c.price_index) for c in real if c.wave == SCORE_WAVE and c.product_id in wanted}
    seen |= {k for k in sim if k[0] in wanted}

    diffs, real_slopes, sim_slopes, corrs = [], [], [], []
    for p in products:
        points = _product_points(p, real_s, sim_s)
        diffs += [s - r for _, r, s in points]
        xs = [i * PRICE_STEP for i, _, _ in points]
        rs, ss = [r for _, r, _ in points], [s for _, _, s in points]
        if len(points) >= 2:
            real_slope, sim_slope = _slope(xs, rs), _slope(xs, ss)
            if real_slope is not None:
                real_slopes.append(real_slope)
                sim_slopes.append(sim_slope)
        r = _pearson(rs, ss) if points else None
        if r is not None:
            corrs.append(r)

    mean_real_slope = fmean(real_slopes) if real_slopes else None
    answers = [v for k, v in sim.items() if k[0] in wanted]
    n_readable = sum(v[0] + v[1] for v in answers)
    n_unreadable = sum(v[2] for v in answers)
    n_all = n_readable + n_unreadable
    return {
        "mae": fmean(abs(d) for d in diffs) if diffs else None,
        "bias": fmean(diffs) if diffs else None,
        "slope_ratio": (fmean(sim_slopes) / mean_real_slope) if mean_real_slope else None,
        "real_slope": mean_real_slope,
        "sim_slope": fmean(sim_slopes) if sim_slopes else None,
        "mean_curve_corr": fmean(corrs) if corrs else None,
        "curve_corr_products": len(corrs),
        "cells_used": len(diffs),
        "cells_skipped": len(seen) - len(diffs),
        "answers": n_readable,
        "unreadable": n_unreadable,
        "unreadable_rate": (n_unreadable / n_all) if n_all else None,
    }


# --- Paired bootstrap ---------------------------------------------------------------------------------------------


def _condition_of(lines: list[dict]) -> str:
    found = {x.get("condition") for x in lines}
    if len(found) != 1:
        raise ValueError(f"one side of the comparison must hold one condition, found {sorted(map(str, found))}")
    return found.pop()


def _percentile(sorted_values: list[float], q: float) -> float:
    """Linear interpolation between order statistics (the usual 'type 7' percentile)."""
    pos = q * (len(sorted_values) - 1)
    lo = int(pos)
    hi = min(lo + 1, len(sorted_values) - 1)
    return sorted_values[lo] + (sorted_values[hi] - sorted_values[lo]) * (pos - lo)


def _errors_by_product(real_s: dict, sim_a: dict, sim_b: dict, products: list[str]) -> dict[str, list]:
    """Per product, (|a - real|, |b - real|) for the cells where real, a and b all have a share."""
    out = {}
    for p in products:
        pairs = []
        for i in sorted({i for (q, i) in real_s if q == p}):
            k = (p, i)
            if k in sim_a and k in sim_b:
                pairs.append((abs(sim_a[k] - real_s[k]), abs(sim_b[k] - real_s[k])))
        out[p] = pairs
    return out


def _mae_diff(errors: dict[str, list], drawn: list[str]) -> float | None:
    """MAE(a) - MAE(b) over the cells of the drawn products (a product drawn twice counts twice)."""
    ea, eb, n = 0.0, 0.0, 0
    for p in drawn:
        for a, b in errors[p]:
            ea += a
            eb += b
            n += 1
    return None if n == 0 else (ea - eb) / n


def bootstrap_diff(real: list[Cell], lines_a: list[dict], lines_b: list[dict], products: list[str],
                   entity_of: dict[int, str] | None, b: int = 2000,
                   seed: int = 20261217) -> tuple[float, float, float]:
    """(diff, low, high): diff = MAE(a) - MAE(b) on the cells both sides answered, with a 95% percentile interval.

    Each of the b draws resamples the products with replacement (all of a product's cells go together), the same
    draw for both sides, so the comparison is paired. With `entity_of` (persona_id -> entity), each draw also
    resamples entities with replacement and rebuilds side a's cell counts, every persona weighted by how many
    times its entity was drawn. Side b is only resampled by product (for `direct` there are no personas).
    """
    products = list(dict.fromkeys(products))
    cond_a, cond_b = _condition_of(lines_a), _condition_of(lines_b)
    real_s = {k: v for k, v in real_shares(real).items() if k[0] in set(products)}
    sim_b = _sim_shares(sim_cells(lines_b, cond_b))
    full = _errors_by_product(real_s, _sim_shares(sim_cells(lines_a, cond_a)), sim_b, products)
    diff = _mae_diff(full, products)
    if diff is None:
        raise ValueError("no cell has a real share and answers from both sides")

    rng = random.Random(seed)
    entity_cells: dict[str, dict] = {}
    if entity_of is not None:
        personas = {x.get("persona_id") for x in final_lines(lines_a)
                    if x.get("product_id") is not None and x.get("status") in ANSWERED}
        missing = sorted(map(str, personas - set(entity_of)))
        if missing:
            raise ValueError(f"no entity for persona(s) {', '.join(missing[:10])} in side a; "
                             "is entity_of from the crowd file these lines were run on?")
        # Counts are linear in the persona weights, so tally each entity once and add them up per draw.
        members: dict[str, set] = defaultdict(set)
        for pid in personas:
            members[entity_of[pid]].add(pid)
        entity_cells = {e: sim_cells(lines_a, cond_a, weights={pid: 1 for pid in pids})
                        for e, pids in members.items()}
    entities = sorted(entity_cells)

    draws = []
    for _ in range(b):
        drawn = [products[rng.randrange(len(products))] for _ in products]
        errors = full
        if entities:
            counts = Counter(entities[rng.randrange(len(entities))] for _ in entities)
            cells: dict[tuple[str, int], list] = defaultdict(lambda: [0, 0, 0])
            for e, times in counts.items():
                for k, (y, n, u) in entity_cells[e].items():
                    cell = cells[k]
                    cell[0] += times * y
                    cell[1] += times * n
                    cell[2] += times * u
            errors = _errors_by_product(real_s, _sim_shares(cells), sim_b, sorted(set(drawn)))
        d = _mae_diff(errors, drawn)
        if d is not None:
            draws.append(d)
    if not draws:
        raise ValueError("no bootstrap draw had a cell answered by both sides")
    draws.sort()
    return diff, _percentile(draws, 0.025), _percentile(draws, 0.975)


def basic_interval(diff: float, low: float, high: float) -> tuple[float, float]:
    """The basic (reverse percentile) bootstrap interval, (2 * diff - high, 2 * diff - low), from bootstrap_diff's
    result. Information only: the verdict uses the percentile interval."""
    return 2 * diff - high, 2 * diff - low


# --- Experiments --------------------------------------------------------------------------------------------------

# (arm whose value is taken, arm it is compared with); the effect is the first minus the second.
EFFECT_ARMS = {
    "framing": ("gain", "loss"),
    "absolute_relative": ("calculator", "jacket"),
    "anchoring_african": ("high", "low"),
    "anchoring_redwood": ("high", "low"),
    "wta_wtp": ("wta", "wtp"),
}


def _effect_arms(experiment: Experiment) -> tuple[str, str]:
    conditions = [a.condition for a in experiment.arms]
    pair = EFFECT_ARMS.get(experiment.id)
    if pair and all(c in conditions for c in pair):
        return pair
    # Not one of the known experiments: choice compares the first arm with the second, numeric the second with
    # the first (the high anchor and WTA are listed second).
    return (conditions[0], conditions[1]) if experiment.kind == "choice" else (conditions[1], conditions[0])


def _first_half(options: tuple[str, ...]) -> set[str]:
    """The options counted as choosing the first side: the first half of the list (the first of two; for the
    framing scale, the three 'favor program A' options of six)."""
    return set(options[: max(1, len(options) // 2)])


def _choice_share(counts: dict[str, int], options: tuple[str, ...]) -> float | None:
    n = sum(counts.values())
    return None if n == 0 else sum(v for k, v in counts.items() if k in _first_half(options)) / n


def _sim_value(answer, options: tuple[str, ...]) -> float | None:
    if options:  # the dollar bins of WTA/WTP: the answer is a label
        try:
            return _amount(str(answer))
        except Exception:
            return None
    try:
        return float(answer)
    except (TypeError, ValueError):
        return None


def experiment_effects(dataset: Dataset, lines: list[dict], condition: str) -> list[dict]:
    """Per experiment: the real and simulated effect, whether their directions match, and sim / real.

    Choice experiments: the difference between the arms in the share choosing an option in the first half of the
    list. Numeric experiments (anchoring, WTA/WTP): the difference in medians, not means, because open-ended
    estimates and the open top bin ("$5,000,000 or more") make means unstable. Anchoring is high minus low;
    WTA/WTP is WTA minus WTP; framing is gain minus loss; absolute/relative is calculator minus jacket.
    """
    final = [x for x in final_lines(lines) if x.get("condition") == condition and x.get("experiment")]
    out = []
    for exp in dataset.experiments:
        plus, minus = _effect_arms(exp)
        arms = {a.condition: a for a in exp.arms}
        mine = [x for x in final if x.get("experiment") == exp.id]
        unreadable = sum(1 for x in mine if x.get("status") == "unreadable")
        real_v, sim_v, n_sim = {}, {}, {}
        for cond in (plus, minus):
            arm = arms[cond]
            answers = [x.get("answer") for x in mine if x.get("arm") == cond and x.get("status") == "ok"]
            if exp.kind == "choice":
                real_v[cond] = _choice_share(arm.counts or {}, arm.options)
                tally = Counter(a for a in answers if a in arm.options)
                n_sim[cond] = sum(tally.values())
                sim_v[cond] = _choice_share(tally, arm.options)
            else:
                values = arm.values or ()
                real_v[cond] = median(values) if values else None
                nums = [v for v in (_sim_value(a, arm.options) for a in answers) if v is not None]
                n_sim[cond] = len(nums)
                sim_v[cond] = median(nums) if nums else None
        real = None if None in (real_v[plus], real_v[minus]) else real_v[plus] - real_v[minus]
        sim = None if None in (sim_v[plus], sim_v[minus]) else sim_v[plus] - sim_v[minus]
        if real is None or sim is None:
            match, ratio = None, None
        else:
            match = (real > 0 and sim > 0) or (real < 0 and sim < 0)
            ratio = sim / real if real != 0 else None
        out.append({
            "id": exp.id, "kind": exp.kind,
            "measure": "share choosing the first half of the options" if exp.kind == "choice"
            else "difference in medians",
            "arms": (plus, minus), "real": real, "sim": sim, "direction_match": match, "size_ratio": ratio,
            "real_arms": real_v, "sim_arms": sim_v, "n_sim": n_sim, "unreadable": unreadable,
        })
    return out
