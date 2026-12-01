# Verification and validation of the early-HARQ confidence gate

**Synthetic demonstration only.** This adds evidence about the synthetic model
in [synthetic-harq-model.md](synthetic-harq-model.md); none of it shows
behaviour on a real network. The work is additive: no existing file changes,
and existing artifacts are read, never rewritten. Results are in
[vv-results.md](vv-results.md), `models/vv_evidence.json` and
[vv-test-results.txt](vv-test-results.txt).

## What the repository documents ask for

Notes on each document are in [document-analysis.md](document-analysis.md).

| Source | Requirement taken from it | Where it is implemented |
| --- | --- | --- |
| README playbook 1 and 8 | Predeclare envelope and pass criteria; absent evidence is a coverage gap, not a pass | `src/vv/acceptance_criteria.json`; `GAP` verdicts |
| README playbook 2, framework elements 4, 5, 12 | Locked test set, artifact integrity, parity of evaluated and deployed builds, independent reproduction | Gates V1–V4; separate certification split |
| README playbook 3 | Calibration overall and by slice; "zero observed failures is not proof of zero risk"; abstain on missing, noisy and out-of-distribution inputs; error versus coverage; sensible, stable decisions | Gates A1–A2, A4–A10, V5–V6; exact Clopper–Pearson bounds; risk-versus-coverage table |
| README FMEA and framework element 10 | Telemetry faults, low confidence, late results, silent dependency change, an independent stop path | `RuntimeGuardian` fallback reasons, circuit breaker, operator-only reset; gates A11–A12 |
| README deployment gates, playbook 5 and 6 | Offline, simulation, target stack, shadow, canary; passing offline does not authorise live control | Staged gates; decision is at most `ELIGIBLE_FOR_OPERATOR_REVIEW`, live actuation always `False` |
| 6G uncertainty-quantification paper (Keramidi et al.) | Predict, calibrate with temperature scaling, then conformal inference; compare expected confidence (80–99%) with achieved coverage | `Predictor`, `uq.conformal_sets`, `uq.coverage_sweep`; gate A3 |
| VIAVI whitepaper p. 18 and README "Safe use of an LLM" | Intent, scenarios, run, structured pass/fail, analyse failures, next iteration; an LLM proposes but never approves and stays out of the control path | `ValidationAgent` loop; fully deterministic, no LLM |
| KDDI AI propagation article p. 10 | Accuracy is reported for unknown regions (vendor-reported RMSE 5.52 to 4.69 dB) | Scenarios outside the trained envelope in `src/vv/scenarios.py` |

## Components

- `src/vv/uq.py` (NumPy only): calibration metrics, exact binomial bounds,
  split-conformal prediction sets, fixed-sequence threshold certification, and
  an input guard (finite values, trained envelope, Mahalanobis distance).
- `src/vv/scenarios.py`: generator that reproduces the repository generator
  exactly at nominal settings, plus abnormal and silently drifting conditions.
- `src/vv/agent.py`: `ValidationAgent` judges the predeclared gates, treats
  missing or crashed evidence as a gap, escalates from the least to the most
  safeguarded candidate and writes a release record. `RuntimeGuardian` issues
  an early decision only when the input guard, ensemble agreement, freshness,
  deadline and certified thresholds all agree; otherwise it falls back to the
  conventional decoder. It opens a circuit breaker when decoder ground truth
  shows a significant risk breach, and only a named operator can reset it.
- `src/run_vv.py`: runs everything and writes the evidence.
- `models/vv_ensemble/`: four extra ensemble members with recorded hashes.

## Method

Two candidates are assessed in order. **baseline** is the committed model,
temperature and inherited thresholds (0.95 / 0.80) with no safeguards.
**hardened** averages the committed model with four members trained on the
training split with other seeds, refits the temperature on the calibration
split, and adds the guard, certified thresholds and outcome monitor.

Data roles are kept apart: training split for fitting, calibration split for
temperature, an independent **certification split** (repository generator,
seed 1004, 100,000 samples) for guard limits, conformal quantiles and
threshold certificates, and the **locked test split** for the final check.
While the code was being developed, the evaluation gates were run only on a
development split (`--eval-seed 1999`, recorded in
[vv-dev-split-results.md](vv-dev-split-results.md)); they were run on the test
split after the criteria were fixed. Gates V1–V4 are the exception: they
re-check numbers already recorded for the test split, so they read it in every
run.

The inherited thresholds imply tolerated error rates of 5% for early ACKs and
20% for early NACKs. A threshold is certified when the exact 95% upper bound
on the error rate among issued decisions is within that rate; thresholds are
walked from most to least conservative and the walk stops at the first
failure. The test split must then not contradict the certificate (exact lower
bound). The breaker opens when the 99.9% lower bound over the last 400
decisions of a type exceeds 1.5 times the tolerated rate.

One criterion changed during development, before the evaluation gates were run
on the test split. A bootstrap upper bound on 10-bin ECE has a noise floor near
0.025 at 6,000 samples, so a perfectly calibrated model would fail a 0.03 limit
in 3–5% of draws ([vv-ece-noise-floor.md](vv-ece-noise-floor.md), from
`src/check_ece_noise_floor.py`). Calibration is therefore certified on the
certification split (A1) and the test split is a non-contradiction check
(A1b), as for the risk gates.

## Reproduce

```sh
python -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
export CUDA_VISIBLE_DEVICES=-1 TF_NUM_INTEROP_THREADS=1 TF_NUM_INTRAOP_THREADS=1
python src/run_vv.py        # writes models/vv_evidence.json and docs/vv-results.md
python tests/test_vv.py
```

`run_vv.py` exits non-zero when no candidate clears the offline gates.
`--retrain` retrains the ensemble members (their hashes then change) and
`--eval-seed N` evaluates a development split without writing anything.

## Limits of this evidence

- All limits in the criteria file are demonstration values. An operator must
  set real ones from service obligations.
- Certificates are marginal over one synthetic distribution. They do not hold
  per slice, under undetected shift, or for real traffic. Each decision type is
  certified at 95% separately.
- The simulation, target-stack and shadow gates have no evidence and stay
  `GAP`: there is no closed-loop twin run, no timing on target hardware (the
  deadline check uses a latency supplied by the caller), and no real telemetry.
- The ensemble, guard and monitor run in Keras and NumPy; the exported TFLite
  model is unchanged and does not contain them.
- The monitor needs decoder ground truth for early decisions and reacts only
  after errors have occurred.
