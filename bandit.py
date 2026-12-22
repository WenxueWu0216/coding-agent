"""Thompson sampling for Bernoulli rewards (pass/fail), used by tune.py to pick prompt and tool variants.

Each arm keeps a Beta(alpha, beta) posterior over its pass rate. Starting from Beta(1, 1), the uniform
prior, a pass adds 1 to alpha and a fail adds 1 to beta, so the posterior is Beta(1 + passes, 1 + fails).

To choose an arm, draw one sample from every arm's posterior and play the arm with the largest draw. An
arm with few pulls has a wide posterior, so it sometimes draws high and gets explored. An arm that keeps
passing has a posterior that is high and narrow, so it wins most draws and gets exploited. Each arm is
played with roughly the probability that it is the best one, so pulls move to good arms as evidence builds.
"""
import random


class ThompsonSampler:
    def __init__(self, arms, seed=0, prior=(1.0, 1.0)):
        arms = list(arms)
        if not arms or len(set(arms)) != len(arms):
            raise ValueError("arms must be a non-empty list of distinct names")
        if min(prior) <= 0:
            raise ValueError("Beta prior parameters must be positive")
        self.arms = arms
        self.rng = random.Random(seed)
        self.alpha = {a: float(prior[0]) for a in arms}
        self.beta = {a: float(prior[1]) for a in arms}
        self.pulls = {a: 0 for a in arms}
        self.passes = {a: 0 for a in arms}

    def select(self):
        """One posterior draw per arm; the arm with the largest draw. Ties go to the earlier arm."""
        draws = {a: self.rng.betavariate(self.alpha[a], self.beta[a]) for a in self.arms}
        return max(self.arms, key=draws.__getitem__)

    def update(self, arm, reward):
        """Record one pass (reward 1) or fail (reward 0) for arm."""
        if reward not in (0, 1, True, False):
            raise ValueError(f"reward must be 0 or 1, got {reward!r}")
        self.alpha[arm] += reward
        self.beta[arm] += 1 - reward
        self.pulls[arm] += 1
        self.passes[arm] += int(reward)

    def mean(self, arm):
        """Posterior mean pass rate: (alpha) / (alpha + beta)."""
        return self.alpha[arm] / (self.alpha[arm] + self.beta[arm])

    def best(self):
        """The arm with the highest posterior mean. This is the arm to recommend, not the next arm to play."""
        return max(self.arms, key=self.mean)

    def _draws(self, n, seed):
        rng = random.Random(seed)   # its own generator, so reporting never changes which arms select() plays
        return {a: [rng.betavariate(self.alpha[a], self.beta[a]) for _ in range(n)] for a in self.arms}

    def interval(self, arm, level=0.95, n=20000, seed=0):
        """Central credible interval of the arm's pass rate, estimated from n posterior draws."""
        rng = random.Random(seed)
        xs = sorted(rng.betavariate(self.alpha[arm], self.beta[arm]) for _ in range(n))
        lo = xs[int((1 - level) / 2 * (n - 1))]
        hi = xs[int((1 + level) / 2 * (n - 1))]
        return lo, hi

    def prob_best(self, n=20000, seed=0):
        """For each arm, the posterior probability that it has the highest pass rate (Monte Carlo)."""
        draws = self._draws(n, seed)
        wins = {a: 0 for a in self.arms}
        for i in range(n):
            wins[max(self.arms, key=lambda a: draws[a][i])] += 1
        return {a: wins[a] / n for a in self.arms}

    def summary(self):
        p_best = self.prob_best()
        return {a: {"pulls": self.pulls[a], "passes": self.passes[a],
                    "alpha": self.alpha[a], "beta": self.beta[a], "mean": round(self.mean(a), 4),
                    "ci95": [round(x, 4) for x in self.interval(a)], "prob_best": round(p_best[a], 4)}
                for a in self.arms}
