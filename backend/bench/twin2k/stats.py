"""Reference points for the pricing score: plain MAE, the human retest ceiling and the sampling-noise floor."""

import random
from statistics import fmean

from . import layout
from .data import Cell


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
    real n_real answers, both drawn from the real share p. Mean over cells, then over b draws."""
    rng = random.Random(seed)
    usable = [(c, n_sim_per_cell[(c.product_id, c.price_index)]) for c in real
              if c.share is not None and (c.product_id, c.price_index) in n_sim_per_cell]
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
