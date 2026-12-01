"""Deterministic V&V agents for the early-HARQ model.

`ValidationAgent` runs the intent -> scenarios -> run -> structured pass/fail ->
analyse failures -> next iteration loop described in the repository
whitepapers; `RuntimeGuardian` supervises the model at inference time. Neither
contains an LLM: gates are judged by code, missing evidence is a gap rather
than a pass, and the agent can recommend but never authorise actuation.
"""

from collections import Counter, deque

import numpy as np

from .uq import EnvelopeGuard, binomial_bounds

FALLBACK, EARLY_ACK, EARLY_NACK = 0, 1, 2  # decision codes of the exported TFLite wrapper
GUARD_REASONS = {
    EnvelopeGuard.INVALID: "INVALID_INPUT",
    EnvelopeGuard.OUT_OF_ENVELOPE: "OUT_OF_ENVELOPE",
    EnvelopeGuard.JOINT_ANOMALY: "JOINT_ANOMALY",
}


class RuntimeGuardian:
    """Issues an early ACK/NACK only when every safeguard agrees; otherwise falls back.

    `predict` maps a feature batch to (ACK probability, ensemble disagreement).
    A threshold of None disables that decision type. `abort_rates` maps
    EARLY_ACK / EARLY_NACK to the error rate at which the circuit breaker
    opens; None switches outcome monitoring off.
    """

    def __init__(self, predict, ack_threshold, nack_threshold, guard=None, disagreement_limit=None,
                 abort_rates=None, window=400, monitor_confidence=0.999, deadline_us=500.0,
                 max_age_ms=1.0):
        self.predict = predict
        self.ack_threshold, self.nack_threshold = ack_threshold, nack_threshold
        self.guard, self.disagreement_limit = guard, disagreement_limit
        self.abort_rates, self.monitor_confidence = abort_rates, monitor_confidence
        self.deadline_us, self.max_age_ms = deadline_us, max_age_ms
        self.outcomes = {code: deque(maxlen=window) for code in (EARLY_ACK, EARLY_NACK)}
        self.mode, self.audit, self.reason_counts = "ACTIVE", [], Counter()

    def decide(self, features, latency_us=0.0, age_ms=0.0):
        """Return (decision codes, reasons) for a batch of feature rows."""
        features = np.asarray(features, np.float32)
        reasons = np.full(len(features), "LOW_CONFIDENCE", dtype=object)
        if self.mode != "ACTIVE":
            reasons[:] = "BREAKER_OPEN"
        elif age_ms > self.max_age_ms:
            reasons[:] = "STALE_INPUT"
        else:
            status = self.guard.check(features) if self.guard else np.zeros(len(features), int)
            usable = features if not self.guard else np.where(
                (status == EnvelopeGuard.INVALID)[:, None], self.guard.mean, features
            )
            p_ack, disagreement = self.predict(usable)
            if latency_us > self.deadline_us:  # a late result must not change live state
                reasons[:] = "DEADLINE_MISS"
            else:
                if self.ack_threshold is not None:
                    reasons[p_ack >= self.ack_threshold] = "EARLY_ACK"
                if self.nack_threshold is not None:
                    reasons[p_ack <= 1.0 - self.nack_threshold] = "EARLY_NACK"
                if self.disagreement_limit is not None:
                    reasons[disagreement > self.disagreement_limit] = "ENSEMBLE_DISAGREEMENT"
                for code, reason in GUARD_REASONS.items():
                    reasons[status == code] = reason
        decisions = np.select(
            [reasons == "EARLY_ACK", reasons == "EARLY_NACK"], [EARLY_ACK, EARLY_NACK], FALLBACK
        )
        self.reason_counts.update(reasons.tolist())
        return decisions, reasons

    def record_outcomes(self, decisions, actual_ack):
        """Feed back decoder ground truth; open the breaker on a significant risk breach."""
        if self.abort_rates is None or self.mode != "ACTIVE":
            return
        decisions, actual_ack = np.asarray(decisions), np.asarray(actual_ack)
        for code, wrong_outcome in ((EARLY_ACK, 0), (EARLY_NACK, 1)):
            window = self.outcomes[code]
            window.extend((actual_ack[decisions == code] == wrong_outcome).tolist())
            lower = binomial_bounds(sum(window), len(window), self.monitor_confidence)[0]
            if lower > self.abort_rates[code]:
                self.mode = "SAFE"
                self.audit.append({
                    "event": "BREAKER_OPEN", "decision_code": code, "errors": int(sum(window)),
                    "window": len(window), "error_rate_lower_bound": lower,
                    "abort_rate": self.abort_rates[code],
                })
                return

    def reset(self, operator):
        """Only a named operator can re-enable early decisions after a trip."""
        if not operator:
            raise ValueError("a named operator must authorise the reset")
        for window in self.outcomes.values():
            window.clear()
        self.mode = "ACTIVE"
        self.audit.append({"event": "OPERATOR_RESET", "operator": operator})


class ValidationAgent:
    """Judges predeclared gates and escalates through candidates until one clears a stage."""

    COMPARE = {
        "<=": lambda value, limit: value <= limit,
        ">=": lambda value, limit: value >= limit,
        "==": lambda value, limit: value == limit,
    }

    def __init__(self, criteria):
        self.criteria = criteria
        self.audit = []

    def judge(self, evidence):
        """Verdict per gate: PASS, FAIL, or GAP when the evidence is absent."""
        verdicts = []
        for gate in self.criteria["gates"]:
            value = evidence.get(gate["metric"])
            if value is None or not np.isfinite(value):
                status = "GAP"
            else:
                status = "PASS" if self.COMPARE[gate["op"]](value, gate["limit"]) else "FAIL"
            verdicts.append({**gate, "value": value, "status": status})
        return verdicts

    def assess(self, candidates):
        """`candidates` maps a name to a zero-argument evidence collector, least safeguarded first."""
        stages, assessments, selected = self.criteria["stages"], {}, None
        for name, collect in candidates.items():
            try:
                evidence = collect()
            except Exception as error:  # a crashed check is missing evidence, never a pass
                evidence = {}
                self.audit.append({"step": "collect", "candidate": name, "error": repr(error)})
            verdicts = self.judge(evidence)
            passed = []
            for stage in stages:
                critical = [v for v in verdicts if v["stage"] == stage and v["critical"]]
                if not critical or any(v["status"] != "PASS" for v in critical):
                    break
                passed.append(stage)
            blocked = stages[len(passed)] if len(passed) < len(stages) else None
            assessments[name] = {
                "stages_passed": passed,
                "blocked_stage": blocked,
                "blockers": [v["id"] for v in verdicts
                             if v["stage"] == blocked and v["critical"] and v["status"] != "PASS"],
                "warnings": [v["id"] for v in verdicts if not v["critical"] and v["status"] != "PASS"],
                "verdicts": verdicts,
            }
            self.audit.append({"step": "judge", "candidate": name, "stages_passed": passed,
                               "blockers": assessments[name]["blockers"]})
            if passed:
                selected = name
                break
            self.audit.append({"step": "escalate", "from": name,
                               "because": assessments[name]["blockers"]})
        last = assessments[selected] if selected else (list(assessments.values()) or [{}])[-1]
        return {
            "decision": "ELIGIBLE_FOR_OPERATOR_REVIEW" if selected else "HOLD",
            "selected_candidate": selected,
            "stages_passed": last.get("stages_passed", []),
            "blocked_stage": last.get("blocked_stage", stages[0]),
            "blockers": last.get("blockers", []),
            "live_actuation_authorized": False,
            "approved_scope": self.criteria.get("operating_envelope") if selected else None,
            "excluded_conditions": [v["requirement"] for v in last.get("verdicts", [])
                                    if v["status"] == "GAP"],
            "residual_risks": self.criteria.get("residual_risks", []),
            "human_inputs_required": self.criteria.get("human_inputs_required", []),
            "assessments": assessments,
            "audit_trail": self.audit,
        }
