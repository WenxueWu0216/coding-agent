"""Tests for the Thompson sampler (bandit.py)."""
import random

import pytest

from bandit import ThompsonSampler


def simulate(rates, pulls, seed):
    s = ThompsonSampler(list(rates), seed=seed)
    env = random.Random(seed + 1000)
    for _ in range(pulls):
        a = s.select()
        s.update(a, int(env.random() < rates[a]))
    return s


def test_posterior_counts_and_mean():
    s = ThompsonSampler(["a", "b"])
    for r in (1, 1, 0):
        s.update("a", r)
    assert (s.alpha["a"], s.beta["a"]) == (3.0, 2.0)
    assert s.pulls["a"] == 3 and s.passes["a"] == 2
    assert s.mean("a") == pytest.approx(0.6)
    assert s.mean("b") == 0.5   # the uniform prior


def test_finds_the_best_arm_and_spends_most_pulls_on_it():
    rates = {"a": 0.5, "b": 0.55, "c": 0.85, "d": 0.3}
    for seed in range(5):
        s = simulate(rates, 400, seed)
        assert s.best() == "c"
        assert s.pulls["c"] > 0.6 * 400
        assert s.pulls["d"] < s.pulls["c"] / 5


def test_still_explores_every_arm():
    s = simulate({"a": 0.9, "b": 0.2, "c": 0.2}, 300, 0)
    assert all(n > 0 for n in s.pulls.values())


def test_same_seed_same_choices():
    a, b = simulate({"x": 0.6, "y": 0.5}, 100, 7), simulate({"x": 0.6, "y": 0.5}, 100, 7)
    assert a.pulls == b.pulls and a.alpha == b.alpha


def test_reporting_does_not_change_later_choices():
    rates = {"x": 0.6, "y": 0.5, "z": 0.4}
    plain = simulate(rates, 50, 3)
    reported = ThompsonSampler(list(rates), seed=3)
    env = random.Random(1003)
    for _ in range(50):
        reported.summary()   # draws posterior samples, but from its own generator
        a = reported.select()
        reported.update(a, int(env.random() < rates[a]))
    assert reported.pulls == plain.pulls


def test_interval_and_prob_best():
    s = ThompsonSampler(["a", "b"])
    for _ in range(40):
        s.update("a", 1)
        s.update("b", 0)
    lo, hi = s.interval("a")
    assert lo < s.mean("a") < hi <= 1
    p = s.prob_best()
    assert p["a"] > 0.99 and sum(p.values()) == pytest.approx(1)
    wide_lo, wide_hi = ThompsonSampler(["c"]).interval("c")   # no data: about 0.025 to 0.975
    assert wide_lo < 0.05 and wide_hi > 0.95


def test_bad_input():
    with pytest.raises(ValueError):
        ThompsonSampler([])
    with pytest.raises(ValueError):
        ThompsonSampler(["a", "a"])
    with pytest.raises(ValueError):
        ThompsonSampler(["a"]).update("a", 0.5)
