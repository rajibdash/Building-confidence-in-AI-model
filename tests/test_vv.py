#!/usr/bin/env python3
"""Tests for the V&V statistics, the agents and the committed V&V evidence."""

import json
import math
from pathlib import Path
import sys
import unittest

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
import run_vv
from vv import scenarios, uq
from vv.agent import EARLY_ACK, EARLY_NACK, FALLBACK, RuntimeGuardian, ValidationAgent


def stub_predict(features):
    """ACK probability read from feature 0; no ensemble disagreement."""
    features = np.asarray(features, np.float64)
    return features[:, 0], np.zeros(len(features))


def rows(*probabilities):
    return np.array([[p, 0, 0, 0, 0, 0, 0, 0] for p in probabilities], np.float32)


class StatisticsTests(unittest.TestCase):
    def test_exact_binomial_bounds(self):
        lower, upper = uq.binomial_bounds(0, 59)
        self.assertEqual(lower, 0.0)
        self.assertAlmostEqual(upper, 1 - 0.05 ** (1 / 59), places=9)  # zero failures, non-zero risk
        self.assertAlmostEqual(uq.binomial_bounds(40, 40)[0], 0.05 ** (1 / 40), places=9)
        k, n = 7, 120
        lower, upper = uq.binomial_bounds(k, n, 0.99)

        def pmf(p, i):
            return math.comb(n, i) * p ** i * (1 - p) ** (n - i)

        self.assertAlmostEqual(sum(pmf(upper, i) for i in range(k + 1)), 0.01, places=9)
        self.assertAlmostEqual(sum(pmf(lower, i) for i in range(k, n + 1)), 0.01, places=9)

    def test_conformal_sets_cover_even_when_miscalibrated(self):
        rng = np.random.default_rng(11)
        for distortion in (1.0, 3.0):  # 3.0 reports badly distorted probabilities
            coverage = []
            for _ in range(200):
                truth = rng.uniform(size=1500)
                labels = (rng.random(1500) < truth).astype(int)
                reported = truth ** distortion
                sets = uq.conformal_sets(reported[:500], labels[:500], reported[500:], 0.1)
                coverage.append(sets[np.arange(1000), labels[500:]].mean())
            self.assertGreaterEqual(np.mean(coverage), 0.9 - 0.004)
            self.assertLessEqual(np.mean(coverage), 0.9 + 0.01)

    def test_certified_threshold_controls_selective_risk(self):
        # ACK probability uniform on [0, 1]: the true error rate above threshold t is (1 - t) / 2,
        # so with alpha = 0.05 any certified threshold below 0.90 is a false certificate.
        rng = np.random.default_rng(12)
        thresholds = []
        for _ in range(100):
            p = rng.uniform(size=40000)
            wrong = rng.random(40000) >= p
            thresholds.append(uq.certify_threshold(p, wrong, alpha=0.05, delta=0.05)["threshold"])
        certified = [t for t in thresholds if t is not None]
        self.assertGreater(len(certified), 90)
        self.assertLessEqual(sum(t < 0.9 - 1e-9 for t in certified), 10)

    def test_scenario_generator_matches_repository_generator(self):
        features, labels = scenarios.generate(1003, 6000)
        with np.load(ROOT / "data/synthetic_harq.npz") as data:
            np.testing.assert_array_equal(features, data["test_features"])
            np.testing.assert_array_equal(labels, data["test_labels"])


class GuardianTests(unittest.TestCase):
    def test_guard_classifies_abnormal_inputs(self):
        with np.load(ROOT / "data/synthetic_harq.npz") as data:
            guard = uq.EnvelopeGuard(data["train_features"], data["calibration_features"])
        nominal = np.array([10.0, 1.0, 2.0, 8.0, 14.0, 1.0, 250.0, 0.5])
        missing, fast, inconsistent = nominal.copy(), nominal.copy(), nominal.copy()
        missing[scenarios.LLR_VARIANCE] = np.nan
        fast[scenarios.DOPPLER] = 900.0
        inconsistent[[scenarios.SINR, scenarios.LLR_MEAN, scenarios.CQI, scenarios.MCS]] = 24.0, 2.4, 0.0, 0.0
        codes = guard.check(np.stack([nominal, missing, fast, inconsistent]))
        self.assertEqual(
            codes.tolist(), [guard.OK, guard.INVALID, guard.OUT_OF_ENVELOPE, guard.JOINT_ANOMALY]
        )
        fresh, _ = scenarios.generate(77, 6000)
        self.assertLess(np.mean(guard.check(fresh) != guard.OK), 0.02)

    def test_guardian_falls_back_when_stale_late_or_unsure(self):
        guardian = RuntimeGuardian(stub_predict, 0.9, 0.8)
        batch = rows(0.95, 0.1, 0.5)
        self.assertEqual(guardian.decide(batch)[0].tolist(), [EARLY_ACK, EARLY_NACK, FALLBACK])
        for kwargs, reason in (({"age_ms": 5.0}, "STALE_INPUT"), ({"latency_us": 900.0}, "DEADLINE_MISS")):
            decisions, reasons = guardian.decide(batch, **kwargs)
            self.assertEqual(decisions.tolist(), [FALLBACK] * 3)
            self.assertEqual(set(reasons), {reason})
        ack_disabled = RuntimeGuardian(stub_predict, None, 0.8)
        self.assertEqual(ack_disabled.decide(batch)[0].tolist(), [FALLBACK, EARLY_NACK, FALLBACK])

    def test_breaker_opens_on_risk_breach_and_needs_a_named_operator(self):
        guardian = RuntimeGuardian(
            stub_predict, 0.9, 0.8, abort_rates={EARLY_ACK: 0.075, EARLY_NACK: 0.3}
        )
        batch = rows(*[0.95] * 100)
        healthy = np.ones(100)
        healthy[::20] = 0  # 5% wrong early ACKs: inside the tolerated rate
        for _ in range(20):
            guardian.record_outcomes(guardian.decide(batch)[0], healthy)
        self.assertEqual(guardian.mode, "ACTIVE")
        failing = np.ones(100)
        failing[::2] = 0
        guardian.record_outcomes(guardian.decide(batch)[0], failing)
        self.assertEqual(guardian.mode, "SAFE")
        decisions, reasons = guardian.decide(batch)
        self.assertTrue(np.all(decisions == FALLBACK))
        self.assertEqual(set(reasons), {"BREAKER_OPEN"})
        with self.assertRaises(ValueError):
            guardian.reset("")
        guardian.reset("noc-operator")
        self.assertEqual(guardian.decide(batch)[0].tolist(), [EARLY_ACK] * 100)
        self.assertEqual(
            [event["event"] for event in guardian.audit], ["BREAKER_OPEN", "OPERATOR_RESET"]
        )


class ValidationAgentTests(unittest.TestCase):
    CRITERIA = {
        "stages": ["offline", "shadow"],
        "gates": [
            {"id": "G1", "stage": "offline", "critical": True, "metric": "error", "op": "<=",
             "limit": 1, "requirement": "bounded error"},
            {"id": "G2", "stage": "offline", "critical": True, "metric": "coverage", "op": ">=",
             "limit": 0.5, "requirement": "useful coverage"},
            {"id": "G3", "stage": "offline", "critical": False, "metric": "latency", "op": "<=",
             "limit": 1, "requirement": "advisory latency"},
            {"id": "G4", "stage": "shadow", "critical": True, "metric": "approval", "op": "==",
             "limit": 1, "requirement": "operator approval"},
        ],
    }

    def test_gaps_and_crashes_block_and_the_agent_escalates(self):
        def crash():
            raise RuntimeError("check failed to run")

        record = ValidationAgent(self.CRITERIA).assess({
            "missing_evidence": lambda: {"error": 0.5, "latency": 0},
            "crashed": crash,
            "strong": lambda: {"error": 0.5, "coverage": 0.9, "latency": 5},
        })
        self.assertEqual(record["decision"], "ELIGIBLE_FOR_OPERATOR_REVIEW")
        self.assertEqual(record["selected_candidate"], "strong")
        self.assertEqual(record["assessments"]["missing_evidence"]["blockers"], ["G2"])
        self.assertEqual(record["assessments"]["crashed"]["blockers"], ["G1", "G2"])
        self.assertEqual(record["assessments"]["strong"]["warnings"], ["G3"])
        self.assertEqual((record["stages_passed"], record["blockers"]), (["offline"], ["G4"]))
        self.assertEqual(record["excluded_conditions"], ["operator approval"])
        self.assertFalse(record["live_actuation_authorized"])

    def test_one_critical_failure_holds_despite_other_passes(self):
        record = ValidationAgent(self.CRITERIA).assess(
            {"only": lambda: {"error": 2, "coverage": 0.99, "latency": 0, "approval": 1}}
        )
        self.assertEqual((record["decision"], record["selected_candidate"]), ("HOLD", None))
        self.assertEqual(record["blockers"], ["G1"])


class CommittedEvidenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.report = run_vv.build_report()
        cls.committed = json.loads((ROOT / "models/vv_evidence.json").read_text())

    def test_committed_evidence_is_reproducible(self):
        self.assertEqual(self.report["decision"]["decision"], self.committed["decision"]["decision"])
        for name, assessment in self.committed["decision"]["assessments"].items():
            rerun = self.report["decision"]["assessments"][name]["verdicts"]
            for recorded, fresh in zip(assessment["verdicts"], rerun):
                self.assertEqual(recorded["status"], fresh["status"], recorded["id"])
                if recorded["value"] is not None:
                    self.assertAlmostEqual(recorded["value"], fresh["value"], delta=1e-6, msg=recorded["id"])

    def test_hardening_removes_the_baseline_blockers(self):
        decision = self.report["decision"]
        baseline, hardened = (decision["assessments"][name] for name in ("baseline", "hardened"))

        def value(assessment, gate):
            return next(v["value"] for v in assessment["verdicts"] if v["id"] == gate)

        self.assertLessEqual({"A9", "A11"}, set(baseline["blockers"]))
        self.assertEqual((value(hardened, "A9"), value(hardened, "A11")), (1.0, 1.0))
        self.assertFalse(decision["live_actuation_authorized"])


if __name__ == "__main__":
    unittest.main()
