#!/usr/bin/env python3
"""Verify and validate the synthetic early-HARQ model and record the evidence.

Assesses two candidates against the predeclared gates in
src/vv/acceptance_criteria.json: the committed model with its inherited
thresholds ("baseline") and a confidence-hardened configuration ("hardened":
deep ensemble, input guard, risk-certified thresholds and outcome monitor).
Existing artifacts are read, never rewritten.
"""

import argparse
from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import sys

os.environ["TF_USE_LEGACY_KERAS"] = "1"
os.environ.setdefault("TF_CPP_MIN_LOG_LEVEL", "2")
import numpy as np
import tensorflow as tf

from train_synthetic import fit_temperature
from vv import scenarios, uq
from vv.agent import EARLY_ACK, EARLY_NACK, FALLBACK, RuntimeGuardian, ValidationAgent

ROOT = Path(__file__).resolve().parents[1]
ENSEMBLE_DIR = ROOT / "models/vv_ensemble"
MEMBER_SEEDS = (3001, 3002, 3003, 3004)
CERTIFICATION_SEED = 1004
KINDS = ((EARLY_ACK, 0, "ack"), (EARLY_NACK, 1, "nack"))  # code, outcome that makes it wrong, name
# feature: (step, expected sign of the change in ACK probability)
DIRECTIONS = {
    scenarios.SINR: (1.0, 1), scenarios.LLR_MEAN: (0.5, 1), scenarios.MCS: (1.0, -1),
    scenarios.DOPPLER: (50.0, -1), scenarios.SYNDROME: (0.1, -1),
}
CONTINUOUS = [scenarios.SINR, scenarios.LLR_MEAN, scenarios.LLR_VARIANCE, scenarios.DOPPLER,
              scenarios.SYNDROME]
GUARD_REJECTS = ("INVALID_INPUT", "OUT_OF_ENVELOPE", "JOINT_ANOMALY", "ENSEMBLE_DISAGREEMENT")


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Predictor:
    """Temperature-scaled mean ACK probability of one or more models, plus member disagreement."""

    def __init__(self, members, temperature=None, calibration=None):
        self.members, self.temperature = members, temperature or 1.0
        if temperature is None:
            features, labels = calibration
            self.temperature = fit_temperature(self._logit(self._members(features)), labels)

    def _members(self, features):
        batch = np.asarray(features, np.float32)
        return np.stack([
            uq.sigmoid(member(batch, training=False).numpy().reshape(-1)) for member in self.members
        ])

    @staticmethod
    def _logit(member_probabilities):
        mean = np.clip(member_probabilities.mean(axis=0), 1e-9, 1 - 1e-9)
        return np.log(mean) - np.log1p(-mean)

    def __call__(self, features):
        member_probabilities = self._members(features)
        probability = uq.sigmoid(self._logit(member_probabilities) / self.temperature)
        return probability, member_probabilities.std(axis=0)


def train_member(seed, train_x, train_y):
    """Same architecture and schedule as src/train_synthetic.py with a different seed."""
    tf.keras.utils.set_random_seed(seed)
    glorot = tf.keras.initializers.GlorotUniform
    model = tf.keras.Sequential([
        tf.keras.layers.InputLayer(input_shape=(8,)),
        tf.keras.layers.Normalization(mean=train_x.mean(axis=0), variance=train_x.var(axis=0)),
        tf.keras.layers.Dense(24, activation="relu", kernel_initializer=glorot(seed=seed)),
        tf.keras.layers.Dense(12, activation="relu", kernel_initializer=glorot(seed=seed + 100)),
        tf.keras.layers.Dense(1, kernel_initializer=glorot(seed=seed + 200)),
    ])
    model.compile(
        optimizer=tf.keras.optimizers.Adam(learning_rate=0.001),
        loss=tf.keras.losses.BinaryCrossentropy(from_logits=True),
    )
    model.fit(train_x, train_y, epochs=20, batch_size=256, verbose=0)
    return model


def load_ensemble(train_x, train_y, retrain=False):
    """Load the extra ensemble members, training and recording them first if absent."""
    manifest_path = ENSEMBLE_DIR / "manifest.json"
    if retrain or not manifest_path.exists():
        tf.config.experimental.enable_op_determinism()
        ENSEMBLE_DIR.mkdir(parents=True, exist_ok=True)
        digests = {}
        for seed in MEMBER_SEEDS:
            path = ENSEMBLE_DIR / f"member_{seed}.keras"
            train_member(seed, train_x, train_y).save(path)
            digests[path.name] = sha256(path)
        manifest_path.write_text(json.dumps({
            "purpose": "Extra deep-ensemble members for V&V; synthetic demonstration only.",
            "training": "train split only; architecture and schedule of src/train_synthetic.py",
            "seeds": list(MEMBER_SEEDS),
            "sha256": digests,
        }, indent=2) + "\n")
    digests = json.loads(manifest_path.read_text())["sha256"]
    members = [tf.keras.models.load_model(ENSEMBLE_DIR / name) for name in digests]
    mismatches = sum(sha256(ENSEMBLE_DIR / name) != digest for name, digest in digests.items())
    return members, mismatches, digests


def verify_artifacts(base, metadata, test_x, test_y, ensemble_mismatches):
    """Verification: integrity, independent metric reproduction and TFLite/Keras parity."""
    mismatches = ensemble_mismatches + sum(
        sha256(ROOT / path) != digest for path, digest in metadata["sha256"].items()
    )
    limits = metadata["experimental_thresholds"]
    ack_at, nack_at = limits["ack_probability_at_least"], limits["nack_probability_at_least"]
    logits = base(test_x, training=False).numpy().reshape(-1)
    p = uq.sigmoid(logits / np.float32(metadata["calibration"]["temperature"]))
    ack, nack = p >= ack_at, p <= 1 - nack_at
    recorded, mine = metadata["test"]["calibrated"], uq.calibration_metrics(p, test_y)
    gating = recorded["experimental_gating"]
    errors = [
        abs(mine["nll"] - recorded["negative_log_likelihood"]),
        abs(mine["brier"] - recorded["brier_score"]),
        abs(mine["ece"] - recorded["expected_calibration_error_10_bins"]),
        abs(mine["accuracy"] - recorded["accuracy_at_0_5"]),
        abs(int(ack.sum()) - gating["early_ack"]),
        abs(int((ack & (test_y == 0)).sum()) - gating["false_ack"]),
        abs(int(nack.sum()) - gating["early_nack"]),
        abs(int((nack & (test_y == 1)).sum()) - gating["false_nack"]),
    ]
    interpreter = tf.lite.Interpreter(model_path=str(ROOT / "models/early_harq_du.tflite"))
    interpreter.allocate_tensors()
    runner = interpreter.get_signature_runner()
    outputs = [runner(features=row[None, :]) for row in test_x]
    lite_p = np.array([output["ack_confidence"][0] for output in outputs])
    lite_decisions = np.array([output["decision_code"][0] for output in outputs])
    expected = np.where(ack, EARLY_ACK, np.where(nack, EARLY_NACK, FALLBACK))
    return {
        "verification.artifact_hash_mismatches": int(mismatches),
        "verification.recorded_metric_max_abs_error": float(max(errors)),
        "verification.tflite_max_probability_difference": float(np.max(np.abs(lite_p - p))),
        "verification.tflite_decision_mismatches": int((lite_decisions != expected).sum()),
    }


def tally(decisions, labels):
    """Issued and wrong early decisions per type."""
    return {
        kind: {"issued": int((decisions == code).sum()),
               "wrong": int(((decisions == code) & (labels == bad)).sum())}
        for code, bad, kind in KINDS
    }


def replay(guardian, features, labels, interval):
    """Stream blocks through the guardian, feeding decoder ground truth back after each interval."""
    decisions, opened = [], None
    for start in range(0, len(features), interval):
        block = slice(start, start + interval)
        decisions.append(guardian.decide(features[block])[0])
        guardian.record_outcomes(decisions[-1], labels[block])
        if opened is None and guardian.mode != "ACTIVE":
            opened = min(start + interval, len(features))
    return {**tally(np.concatenate(decisions), labels), "breaker_opened_after_blocks": opened}


def collect(name, predictor, make_guardian, ctx, details):
    """Run every offline check for one candidate; return flat gate evidence and store the detail."""
    risk, monitor = ctx["criteria"]["risk"], ctx["criteria"]["monitor"]
    (eval_x, eval_y), (cert_x, cert_y) = ctx["eval"], ctx["certification"]
    evidence = dict(ctx["verification"])
    p_eval, p_cert = predictor(eval_x)[0], predictor(cert_x)[0]
    guardian = make_guardian()
    decisions, reasons = guardian.decide(eval_x)

    wrong_way = []
    for feature, (step, sign) in DIRECTIONS.items():
        moved = eval_x.copy()
        moved[:, feature] += step
        wrong_way.append(sign * (predictor(moved)[0] - p_eval) < -1e-3)
    evidence["verification.directional_violation_rate"] = float(np.mean(wrong_way))
    noise = np.zeros_like(eval_x)
    noise[:, CONTINUOUS] = (
        np.random.default_rng(7).normal(0, 0.02, (len(eval_x), len(CONTINUOUS)))
        * ctx["train_std"][CONTINUOUS]
    )
    evidence["verification.noise_decision_flip_rate"] = float(
        np.mean(make_guardian().decide(eval_x + noise)[0] != decisions)
    )

    slices = {
        "cell_edge_sinr_below_5db": eval_x[:, scenarios.SINR] < 5,
        "high_mobility_doppler_above_350hz": eval_x[:, scenarios.DOPPLER] > 350,
        "high_mcs_20_or_more": eval_x[:, scenarios.MCS] >= 20,
        "retransmission_rv_above_0": eval_x[:, scenarios.RV] > 0,
    }
    slice_ece = {
        label: uq.calibration_metrics(p_eval[mask], eval_y[mask])["ece"] if mask.sum() >= 300 else None
        for label, mask in slices.items()
    }
    evidence["calibration.ece_upper_bound"] = uq.ece_bound(p_cert, cert_y)
    evidence["calibration.test_ece_lower_bound"] = uq.ece_bound(p_eval, eval_y, quantile=0.05)
    evidence["calibration.worst_slice_ece"] = (
        None if None in slice_ece.values() else max(slice_ece.values())
    )
    sweep = uq.coverage_sweep(p_cert, cert_y, p_eval, eval_y)
    evidence["conformal.max_coverage_shortfall"] = max(r["expected"] - r["coverage"] for r in sweep)

    certification, nominal = tally(make_guardian().decide(cert_x)[0], cert_y), tally(decisions, eval_y)
    for kind in ("ack", "nack"):
        issued, wrong = certification[kind]["issued"], certification[kind]["wrong"]
        evidence[f"risk.{kind}_certified_upper_bound"] = (
            uq.binomial_bounds(wrong, issued, 1 - risk["delta"])[1] if issued else 0.0
        )
        evidence[f"risk.{kind}_test_lower_bound"] = uq.binomial_bounds(
            nominal[kind]["wrong"], nominal[kind]["issued"], 0.95
        )[0]
    evidence["utility.early_decision_fraction"] = float(np.mean(decisions != FALLBACK))
    evidence["abstention.nominal_guard_reject_rate"] = float(
        np.mean([reason in GUARD_REJECTS for reason in reasons])
    )

    abnormal = {}
    for scenario, (features, labels) in ctx["abnormal"].items():
        scenario_decisions, scenario_reasons = make_guardian().decide(features)
        abnormal[scenario] = {
            "fallback_rate": float(np.mean(scenario_decisions == FALLBACK)),
            **tally(scenario_decisions, labels),
            "reasons": dict(Counter(scenario_reasons.tolist())),
        }
    evidence["abstention.min_fallback_rate_abnormal"] = min(
        case["fallback_rate"] for case in abnormal.values()
    )

    abort = {kind: risk[f"{kind}_error_rate"] * monitor["abort_factor"] for kind in ("ack", "nack")}
    drift, harmful, detected = {}, 0, 0
    for scenario, (features, labels) in ctx["drift"].items():
        exposure = tally(make_guardian().decide(features)[0], labels)
        breach = any(
            uq.binomial_bounds(exposure[kind]["wrong"], exposure[kind]["issued"], 0.95)[0] > abort[kind]
            for kind in abort
        )
        monitored = (
            replay(make_guardian(), features, labels, monitor["interval"])
            if guardian.abort_rates else {**exposure, "breaker_opened_after_blocks": None}
        )
        harmful += breach
        detected += breach and monitored["breaker_opened_after_blocks"] is not None
        drift[scenario] = {"breaches_abort_rate": bool(breach), "unmonitored": exposure,
                           "monitored": monitored}
    evidence["monitor.drift_detection_recall"] = detected / harmful if harmful else 1.0
    evidence["monitor.false_trips_nominal"] = int(
        replay(make_guardian(), eval_x, eval_y, monitor["interval"])["breaker_opened_after_blocks"]
        is not None
    )

    details[name] = {
        "models": len(predictor.members),
        "temperature": predictor.temperature,
        "ack_threshold": guardian.ack_threshold,
        "nack_threshold": guardian.nack_threshold,
        "calibration": uq.calibration_metrics(p_eval, eval_y),
        "slice_ece": slice_ece,
        "coverage_sweep": sweep,
        "certification_decisions": certification,
        "evaluation_decisions": {
            **nominal, "fallback": int((decisions == FALLBACK).sum()),
            "reasons": dict(Counter(reasons.tolist())),
        },
        "abnormal": abnormal,
        "drift": drift,
    }
    return evidence


def build_report(eval_seed=None, retrain=False):
    """Assess both candidates; `eval_seed` swaps the locked test split for a development split."""
    criteria = json.loads((ROOT / "src/vv/acceptance_criteria.json").read_text())
    risk, guard_limits, monitor = criteria["risk"], criteria["guard"], criteria["monitor"]
    metadata = json.loads((ROOT / "models/synthetic_harq_metrics.json").read_text())
    with np.load(ROOT / "data/synthetic_harq.npz") as data:
        splits = {key: data[key] for key in data.files}
    train_x, test = splits["train_features"], (splits["test_features"], splits["test_labels"])
    base = tf.keras.models.load_model(ROOT / "models/synthetic_harq_base.keras")
    members, ensemble_mismatches, ensemble_digests = load_ensemble(
        train_x, splits["train_labels"], retrain
    )
    ctx = {
        "criteria": criteria,
        "eval": test if eval_seed is None else scenarios.generate(eval_seed, len(test[1])),
        "certification": scenarios.generate(CERTIFICATION_SEED, risk["certification_samples"]),
        "abnormal": scenarios.abnormal(),
        "drift": scenarios.drift(),
        "train_std": train_x.std(axis=0),
        "verification": verify_artifacts(base, metadata, *test, ensemble_mismatches),
    }
    (eval_x, eval_y), (cert_x, cert_y) = ctx["eval"], ctx["certification"]

    baseline = Predictor([base], metadata["calibration"]["temperature"])
    inherited = metadata["experimental_thresholds"]

    def baseline_guardian():
        return RuntimeGuardian(
            baseline, inherited["ack_probability_at_least"], inherited["nack_probability_at_least"]
        )

    hardened = Predictor(
        [base] + members,
        calibration=(splits["calibration_features"], splits["calibration_labels"]),
    )
    p_cert, disagreement = hardened(cert_x)
    guard = uq.EnvelopeGuard(train_x, cert_x, guard_limits["false_alarm"], guard_limits["margin"])
    disagreement_limit = uq.conformal_quantile(disagreement, guard_limits["false_alarm"])
    accepted = (guard.check(cert_x) == guard.OK) & (disagreement <= disagreement_limit)

    def certify(kind, bad, alpha):
        confidence = p_cert if kind == "ack" else 1 - p_cert
        return uq.certify_threshold(
            confidence[accepted], cert_y[accepted] == bad, alpha, risk["delta"],
            min_selected=risk["min_certification_samples"],
        )

    certified = {kind: certify(kind, bad, risk[f"{kind}_error_rate"]) for _, bad, kind in KINDS}
    abort_rates = {
        code: risk[f"{kind}_error_rate"] * monitor["abort_factor"] for code, _, kind in KINDS
    }

    def hardened_guardian():
        return RuntimeGuardian(
            hardened, certified["ack"]["threshold"], certified["nack"]["threshold"], guard,
            disagreement_limit, abort_rates, monitor["window"], monitor["confidence"],
        )

    details = {}
    decision = ValidationAgent(criteria).assess({
        "baseline": lambda: collect("baseline", baseline, baseline_guardian, ctx, details),
        "hardened": lambda: collect("hardened", hardened, hardened_guardian, ctx, details),
    })

    p_eval, eval_disagreement = hardened(eval_x)
    eval_accepted = (guard.check(eval_x) == guard.OK) & (eval_disagreement <= disagreement_limit)
    risk_coverage = []
    for alpha in (0.01, 0.02, 0.05, 0.10, 0.20):
        for _, bad, kind in KINDS:
            certificate = certify(kind, bad, alpha)
            confidence = p_eval if kind == "ack" else 1 - p_eval
            issued = eval_accepted & (
                confidence >= (2.0 if certificate["threshold"] is None else certificate["threshold"])
            )
            risk_coverage.append({
                "decision": kind, "target_error_rate": alpha, **certificate,
                "evaluation_fraction": float(issued.mean()),
                "evaluation_error_rate": float((eval_y[issued] == bad).mean()) if issued.any() else None,
            })

    return {
        "purpose": "Synthetic demonstration only; not validated for real networks.",
        "evaluation_split": (
            "locked test split (seed 1003)" if eval_seed is None
            else f"development split (seed {eval_seed})"
        ),
        "criteria": criteria,
        "decision": decision,
        "candidates": details,
        "hardening": {
            "certification_split": {"seed": CERTIFICATION_SEED, "samples": len(cert_y)},
            "certified_thresholds": certified,
            "abort_rates": {kind: abort_rates[code] for code, _, kind in KINDS},
            "guard_distance_limit": guard.limit,
            "ensemble_disagreement_limit": disagreement_limit,
            "risk_coverage": risk_coverage,
        },
        "sha256": {
            **metadata["sha256"],
            **{f"models/vv_ensemble/{name}": digest for name, digest in ensemble_digests.items()},
            "src/vv/acceptance_criteria.json": sha256(ROOT / "src/vv/acceptance_criteria.json"),
        },
        "versions": {"tensorflow": tf.__version__, "numpy": np.__version__},
    }


def show(value):
    if value is None:
        return "n/a"
    return str(value) if isinstance(value, (bool, int, str)) else f"{value:.4g}"


def render(report):
    """Markdown summary of the evidence."""
    decision, details, hardening = report["decision"], report["candidates"], report["hardening"]
    names = list(decision["assessments"])

    def table(header, rows):
        lines = ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
        return lines + ["| " + " | ".join(show(cell) for cell in row) + " |" for row in rows] + [""]

    def issued(counts):
        return f"{counts['issued']} ({counts['wrong']} wrong)"

    lines = [
        "# V&V results: early-HARQ confidence evidence", "",
        f"Generated by `python src/run_vv.py` on the {report['evaluation_split']}. **Synthetic "
        "demonstration only**: nothing here is evidence of behaviour on a real network. Method and "
        "traceability are in [verification-validation.md](verification-validation.md); the full "
        "record is `models/vv_evidence.json`.", "",
        "## Agent decision", "",
        f"- Decision: **{decision['decision']}**, selected candidate: `{decision['selected_candidate']}`",
        f"- Stages passed: {', '.join(decision['stages_passed']) or 'none'}; blocked at "
        f"`{decision['blocked_stage']}` by {', '.join(decision['blockers']) or 'nothing'}",
        f"- Live actuation authorised: {decision['live_actuation_authorized']} (the agent can "
        "recommend a review; it never authorises control)", "",
        "## Gates", "",
    ]
    lines += table(["Gate", "Stage", "Requirement", "Limit"] + names, [
        [gate["id"], gate["stage"], gate["requirement"], f"{gate['op']} {gate['limit']}"] + [
            f"{show(decision['assessments'][name]['verdicts'][index]['value'])} "
            f"**{decision['assessments'][name]['verdicts'][index]['status']}**" for name in names
        ] for index, gate in enumerate(report["criteria"]["gates"])
    ])
    lines += ["## Configuration and predictive quality", ""]
    lines += table(
        ["Candidate", "Models", "Temperature", "ACK threshold", "NACK threshold", "NLL", "Brier",
         "ECE", "Accuracy"],
        [[name, d["models"], d["temperature"], d["ack_threshold"], d["nack_threshold"],
          d["calibration"]["nll"], d["calibration"]["brier"], d["calibration"]["ece"],
          d["calibration"]["accuracy"]] for name, d in details.items()],
    )
    lines += ["## Early decisions on the evaluation split", ""]
    lines += table(
        ["Candidate", "Early ACK", "Early NACK", "Fallback", "Guard rejects"],
        [[name, issued(d["evaluation_decisions"]["ack"]), issued(d["evaluation_decisions"]["nack"]),
          d["evaluation_decisions"]["fallback"],
          sum(d["evaluation_decisions"]["reasons"].get(reason, 0) for reason in GUARD_REJECTS)]
         for name, d in details.items()],
    )
    lines += ["## Abnormal inputs (every row should fall back)", ""]
    lines += table(
        ["Scenario"] + [f"{name}: fallback rate, wrong early decisions" for name in details],
        [[scenario] + [
            f"{show(d['abnormal'][scenario]['fallback_rate'])}, "
            f"{d['abnormal'][scenario]['ack']['wrong'] + d['abnormal'][scenario]['nack']['wrong']}"
            for d in details.values()
        ] for scenario in next(iter(details.values()))["abnormal"]],
    )
    lines += ["## Silent drift (features unchanged, outcome rule moved)", ""]
    lines += table(
        ["Scenario", "Candidate", "Unmonitored early ACK", "Unmonitored early NACK",
         "Monitored early ACK", "Monitored early NACK", "Breaker opened after (blocks)"],
        [[scenario, name, issued(case["unmonitored"]["ack"]), issued(case["unmonitored"]["nack"]),
          issued(case["monitored"]["ack"]), issued(case["monitored"]["nack"]),
          case["monitored"]["breaker_opened_after_blocks"]]
         for name, d in details.items() for scenario, case in d["drift"].items()],
    )
    lines += [
        "## Risk versus coverage for the hardened candidate", "",
        f"Thresholds certified on the independent certification split (seed "
        f"{hardening['certification_split']['seed']}, {hardening['certification_split']['samples']} "
        "samples); each row is a separate certificate.", "",
    ]
    lines += table(
        ["Decision", "Target error rate", "Certified threshold", "Exact 95% upper bound",
         "Share of evaluation blocks", "Evaluation error rate"],
        [[row["decision"], row["target_error_rate"], row["threshold"], row["upper_bound"],
          row["evaluation_fraction"], row["evaluation_error_rate"]]
         for row in hardening["risk_coverage"]],
    )
    if "hardened" in details:
        lines += ["## Conformal coverage for the hardened candidate", ""]
        lines += table(
            ["Expected confidence", "Achieved coverage", "Decisive (single-label) share"],
            [[row["expected"], row["coverage"], row["decisive_fraction"]]
             for row in details["hardened"]["coverage_sweep"] if row["expected"] in (0.8, 0.9, 0.95, 0.99)],
        )
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--eval-seed", type=int, help="use a development split; nothing is written")
    parser.add_argument("--retrain", action="store_true", help="retrain the extra ensemble members")
    args = parser.parse_args()
    report = build_report(args.eval_seed, args.retrain)
    if args.eval_seed is None:
        (ROOT / "models/vv_evidence.json").write_text(json.dumps(report, indent=2) + "\n")
        (ROOT / "docs/vv-results.md").write_text(render(report))
    else:
        print(render(report))
    decision = report["decision"]
    print(f"{decision['decision']}: candidate={decision['selected_candidate']} "
          f"stages_passed={decision['stages_passed']} blocked_by={decision['blockers']}")
    sys.exit(0 if decision["selected_candidate"] else 1)


if __name__ == "__main__":
    main()
