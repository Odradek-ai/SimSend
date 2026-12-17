"""Reference points: MAE, the retest ceiling and the sampling-noise floor."""

import pytest

from bench.twin2k import layout
from bench.twin2k.data import Cell
from bench.twin2k.stats import mae, real_floor, retest_mae, sample_floor


def test_mae_known_values():
    assert mae([(0.2, 0.5), (0.4, 0.4)]) == pytest.approx(0.15)


def test_retest_value():
    cells = [Cell("p", 0, 1.0, "w1_3", 8, 2), Cell("p", 0, 1.0, "w4", 6, 4),
             Cell("p", 1, 2.0, "w1_3", 5, 5), Cell("p", 1, 2.0, "w4", 5, 5)]
    assert retest_mae(cells) == pytest.approx(0.1)


def test_retest_none_without_wave4(monkeypatch):
    monkeypatch.setattr(layout, "PRICING_IN_WAVE4", False)
    assert retest_mae([Cell("p", 0, 1.0, "w1_3", 8, 2)]) is None


def test_floor_shrinks_with_bigger_samples():
    real = [Cell("p", i, float(i), "w1_3", 10 + i, 20 - i) for i in range(5)]
    small = sample_floor(real, {("p", i): 20 for i in range(5)}, b=200)
    big = sample_floor(real, {("p", i): 400 for i in range(5)}, b=200)
    assert big < small
    assert big == sample_floor(real, {("p", i): 400 for i in range(5)}, b=200)


def test_floor_ignores_wave4_cells():
    real = [Cell("p", i, float(i), "w1_3", 10 + i, 20 - i) for i in range(5)]
    n_sim = {("p", i): 30 for i in range(5)}
    with_w4 = real + [Cell("p", i, float(i), "w4", 29, 1) for i in range(5)]  # a very different share
    assert sample_floor(with_w4, n_sim, b=100) == sample_floor(real, n_sim, b=100)


def test_real_floor_is_the_real_side_noise_only():
    # One cell, p = 0.5, 4 real answers: E|X/4 - 0.5| for X ~ Bin(4, 0.5) is 3/16.
    real = [Cell("p", 0, 1.0, "w1_3", 2, 2)]
    assert real_floor(real, {("p", 0)}, b=4000) == pytest.approx(3 / 16, abs=0.01)
    assert real_floor(real, {("p", 0)}, b=200) == real_floor(real, {("p", 0)}, b=200)


def test_real_floor_is_below_the_sample_floor():
    real = [Cell("p", i, float(i), "w1_3", 10 + i, 20 - i) for i in range(5)]
    cells = {("p", i) for i in range(5)}
    assert real_floor(real, cells, b=300) < sample_floor(real, {c: 80 for c in cells}, b=300)
    with_w4 = real + [Cell("p", i, float(i), "w4", 29, 1) for i in range(5)]
    assert real_floor(with_w4, cells, b=100) == real_floor(real, cells, b=100)
