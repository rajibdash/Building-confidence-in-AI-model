"""Uncertainty quantification and statistical evidence helpers (NumPy only).

Implements the predict -> calibrate -> conformal-inference method of the 6G
uncertainty-quantification paper in docs/whitepapers for binary ACK/NACK
outputs, exact binomial bounds so that zero observed failures is never read as
zero risk, and an input guard for the operating envelope.
"""

import numpy as np


def sigmoid(logits):
    return 1.0 / (1.0 + np.exp(-np.clip(np.asarray(logits, np.float64), -80, 80)))


def calibration_metrics(p_ack, labels, bins=10):
    """NLL, Brier score, equal-width expected calibration error and accuracy."""
    p = np.asarray(p_ack, np.float64).reshape(-1)
    y = np.asarray(labels, np.float64).reshape(-1)
    clipped = np.clip(p, 1e-12, 1 - 1e-12)
    index = np.minimum((p * bins).astype(int), bins - 1)
    ece = sum(
        np.mean(index == b) * abs(p[index == b].mean() - y[index == b].mean())
        for b in np.unique(index)
    )
    return {
        "samples": int(len(p)),
        "nll": float(-np.mean(y * np.log(clipped) + (1 - y) * np.log(1 - clipped))),
        "brier": float(np.mean((p - y) ** 2)),
        "ece": float(ece),
        "accuracy": float(np.mean((p >= 0.5) == (y == 1))),
    }


def ece_bound(p_ack, labels, quantile=0.95, resamples=200, seed=0):
    """Bootstrap quantile of the expected calibration error (0.95 upper, 0.05 lower bound)."""
    p, y = np.asarray(p_ack), np.asarray(labels)
    rng = np.random.default_rng(seed)
    draws = []
    for _ in range(resamples):
        rows = rng.integers(0, len(p), len(p))
        draws.append(calibration_metrics(p[rows], y[rows])["ece"])
    return float(np.quantile(draws, quantile))


def _binomial_cdf(k, n, p):
    """P(X <= k) for X ~ Binomial(n, p), summed in log space."""
    if k < 0:
        return 0.0
    if k >= n:
        return 1.0
    i = np.arange(k + 1)
    log_choose = np.concatenate(([0.0], np.cumsum(np.log(n - i[:-1]) - np.log(i[1:]))))
    log_pmf = log_choose + i * np.log(p) + (n - i) * np.log1p(-p)
    peak = log_pmf.max()
    return float(min(1.0, np.exp(peak) * np.exp(log_pmf - peak).sum()))


def binomial_bounds(k, n, confidence=0.95):
    """Exact one-sided Clopper-Pearson (lower, upper) bounds for a rate k / n."""
    if n == 0:
        return 0.0, 1.0
    tail = 1.0 - confidence

    def boundary(below):
        low, high = 0.0, 1.0
        for _ in range(60):
            middle = (low + high) / 2
            low, high = (middle, high) if below(middle) else (low, middle)
        return (low + high) / 2

    upper = 1.0 if k >= n else boundary(lambda p: _binomial_cdf(k, n, p) > tail)
    lower = 0.0 if k <= 0 else boundary(lambda p: 1.0 - _binomial_cdf(k - 1, n, p) < tail)
    return lower, upper


def conformal_quantile(scores, alpha):
    """Finite-sample-corrected (1 - alpha) quantile of reference scores."""
    scores = np.sort(np.asarray(scores, np.float64))
    rank = int(np.ceil((len(scores) + 1) * (1 - alpha)))
    return float(scores[rank - 1]) if rank <= len(scores) else float("inf")


def conformal_sets(p_reference, y_reference, p_ack, alpha):
    """Split-conformal ACK/NACK prediction sets with >= 1 - alpha marginal coverage.

    Returns a boolean array [n, 2]: column 0 says NACK is in the set, column 1 ACK.
    """
    p_reference = np.asarray(p_reference, np.float64)
    scores = np.where(np.asarray(y_reference) == 1, 1 - p_reference, p_reference)
    limit = conformal_quantile(scores, alpha)
    p_ack = np.asarray(p_ack, np.float64)
    return np.column_stack((p_ack <= limit, 1 - p_ack <= limit))


def coverage_sweep(p_reference, y_reference, p_ack, labels, levels=None):
    """Expected confidence versus achieved coverage (the paper's PICP) and set efficiency."""
    levels = np.round(np.arange(0.80, 0.995, 0.01), 2) if levels is None else levels
    labels = np.asarray(labels).astype(int)
    rows = []
    for level in levels:
        sets = conformal_sets(p_reference, y_reference, p_ack, 1 - level)
        rows.append({
            "expected": float(level),
            "coverage": float(sets[np.arange(len(labels)), labels].mean()),
            "decisive_fraction": float((sets.sum(axis=1) == 1).mean()),
        })
    return rows


def certify_threshold(confidence, wrong, alpha, delta=0.05, grid=None, min_selected=1000):
    """Least conservative threshold whose error rate among issued decisions is certified.

    Fixed-sequence testing: walk the grid from the most conservative threshold
    that has at least `min_selected` supporting samples, accept while the exact
    (1 - delta) upper bound on the error rate stays <= alpha, and stop at the
    first failure. A threshold of None means the decision type stays disabled.
    """
    confidence, wrong = np.asarray(confidence, np.float64), np.asarray(wrong, bool)
    grid = np.round(np.arange(0.99, 0.495, -0.01), 2) if grid is None else grid
    result = {"threshold": None, "selected": 0, "errors": 0, "upper_bound": 0.0}
    for threshold in grid:
        mask = confidence >= threshold
        selected, errors = int(mask.sum()), int(wrong[mask].sum())
        if selected < min_selected:
            continue
        upper = binomial_bounds(errors, selected, 1 - delta)[1]
        if upper > alpha:
            break
        result = {"threshold": float(threshold), "selected": selected, "errors": errors, "upper_bound": upper}
    return result


class EnvelopeGuard:
    """Flags inputs that are invalid, outside the trained envelope, or jointly atypical."""

    OK, INVALID, OUT_OF_ENVELOPE, JOINT_ANOMALY = range(4)

    def __init__(self, train_x, reference_x, false_alarm=0.01, margin=0.05):
        train_x = np.asarray(train_x, np.float64)
        span = train_x.max(axis=0) - train_x.min(axis=0)
        self.low = train_x.min(axis=0) - margin * span
        self.high = train_x.max(axis=0) + margin * span
        self.mean = train_x.mean(axis=0)
        self.precision = np.linalg.inv(np.cov(train_x, rowvar=False))
        self.limit = conformal_quantile(self.distance(reference_x), false_alarm)

    def distance(self, x):
        """Squared Mahalanobis distance to the training distribution."""
        delta = np.asarray(x, np.float64) - self.mean
        return np.einsum("ij,jk,ik->i", delta, self.precision, delta)

    def check(self, x):
        x = np.asarray(x, np.float64)
        finite = np.isfinite(x).all(axis=1)
        safe = np.where(finite[:, None], x, self.mean)
        code = np.where(self.distance(safe) > self.limit, self.JOINT_ANOMALY, self.OK)
        outside = ((safe < self.low) | (safe > self.high)).any(axis=1)
        code = np.where(outside, self.OUT_OF_ENVELOPE, code)
        return np.where(finite, code, self.INVALID)
