# Analysis of the repository documents

Notes on `README.md` and the three whitepapers in `docs/whitepapers/` (the PDF
in the repository root is a byte-identical copy of the VIAVI whitepaper), and
what each contributed to the V&V work in
[verification-validation.md](verification-validation.md).

README lines 1–272 and the 6G paper were read in full. README lines 273–828,
the VIAVI whitepaper and the KDDI article were summarised by an automated
reading pass over extracted text and were not cross-checked line by line. Page
numbers refer to the extracted PDF text.

## README.md

- **Thesis.** Confidence is evidence that a specific model version behaves
  acceptably for a defined use case, network and set of conditions. A high
  model score is not a release decision. The three pillars are calibration and
  uncertainty quantification, explainable AI, and safe validation with network
  digital twins.
- **Concerns raised.** Rare events are scarce in live data; hardware can fail
  without alarms; AI workload can overload transport or fronthaul; the choice
  between GPUs and custom silicon; lifecycle management.
- **L1/L2 constraints.** Hard real-time deadlines (often below 500 µs),
  constrained edge hardware, and channels the training data never covered.
- **Pre-deployment playbook (8 steps).** Operating envelope and pass criteria;
  representative data and simulator; offline performance, uncertainty and
  control behaviour; integration and recovery; pre-traffic evidence versus
  production exposure; release tied to service protection and ROI; network and
  climatic conditions; do-not-skip checks.
- **Robustness framework.** Twelve lifecycle elements, eight measurement
  areas, failure modes by model family, an operational FMEA, and six deployment
  gates from offline evaluation to controlled expansion.
- **LLM use (lines 316–328).** LLM output is a proposal. Tools are typed and
  schema-validated, KPI evaluation is independent of the LLM, a human approves,
  and the assistant stays out of network control and never approves its own
  output.
- **Whitepaper digest (lines 341–811).** Restates the VIAVI whitepaper and
  lists figures that differ inside it (for example 100× versus 10× simulation
  speed). It marks capabilities and results as vendor-reported.

The README gives no numeric limits; it says the operator must set them. That
is why every limit in `src/vv/acceptance_criteria.json` is a demonstration
value.

## 6G uncertainty-quantification paper (Keramidi et al.)

- **Problem.** Over- or under-confident models lead to resource under- or
  over-provisioning, and so to SLA violations or wasted capacity.
- **Method.** Three steps: probabilistic prediction (mean and standard
  deviation), calibration by temperature scaling, and conformal inference
  (conformalized quantile regression) with AWS Fortuna.
- **Experiment.** Hourly SMS, call and internet activity for one grid cell of
  the Telecom Italia Milan dataset, split 60/20/20 without shuffling. An LSTM
  and a 1D-CNN are compared; the LSTM has the lower error throughout (internet
  RMSE 1274 versus 1664).
- **Findings.** For expected confidence from 80% to 99%, calibration always
  raised the achieved coverage (PICP). Coverage rises with the margin of error,
  but not linearly.
- **Taken from it.** The three-step method, applied to binary ACK/NACK outputs
  as prediction sets, and the check of expected confidence against achieved
  coverage (gate A3).
- **Limits.** It covers forecasting on one cell and does not test shifted
  conditions.

## VIAVI whitepaper (30 pages)

- **Thesis.** Deploying AI in the RAN depends on realistic data, repeatable
  validation and safe workflows, which the vendor's digital-twin platform is
  presented as providing.
- **Intent-to-deployment loop (p. 18).** An LLM turns an operator objective
  into scenarios and targets; the twin runs them; a validation engine issues a
  structured pass/fail and a CI/CD gate; the LLM analyses failures and proposes
  the next iteration. The LLM is optional (p. 17).
- **Reported results.** Energy savings of 10–20% and 15–30%, beam-management
  gains up to 20%, and spectral-efficiency gains of 4.4% and 13.7% (pp. 21–22,
  29). These come from the vendor's own simulation and internal reports.
- **Taken from it.** The loop structure of `ValidationAgent`. None of the
  performance figures are used.

## KDDI AI propagation article (11 pages)

- **Thesis.** A high-fidelity RAN digital twin needs accurate propagation. The
  model is trained on measured commercial-network data with building-map
  features and estimated reflection and diffraction paths.
- **Reported results.** Path-loss RMSE in unknown regions improves from 5.52 dB
  to 4.69 dB (p. 10); a 25% improvement in locations meeting a speed criterion
  and over 95% less work time (pp. 4, 6). These are company-reported.
- **Taken from it.** Accuracy is judged on regions the model has not seen,
  which motivates the out-of-envelope scenarios in `src/vv/scenarios.py`.

## What the documents do not provide

None of them states early-HARQ thresholds, tolerated error rates or fallback
behaviour. The 5% and 20% error rates in the criteria are derived from the
thresholds already in this repository (0.95 and 0.80), not from these sources.
