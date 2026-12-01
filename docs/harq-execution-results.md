# Early HARQ execution results

Run on 2026-12-01 against commit `5a4b355fc4703aa96de72094de553912fc6fa3d7`.

## Environment

- Linux x86_64, Python 3.12.3
- TensorFlow 2.16.2, tf-keras 2.16.0, NumPy 1.26.4
- CPU inference; `TF_NUM_INTEROP_THREADS=1`, `TF_NUM_INTRAOP_THREADS=1`,
  and `TF_CPP_MIN_LOG_LEVEL=2`

The scripts ran sequentially in an isolated copy of the repository using:

```sh
python src/harqtfwrap.py
python tests/test.py
```

The source script overwrites `models/early_harq_du.tflite`; use an isolated
copy if the existing artifact must be preserved. The generated artifact from
this run was used by the test and was not committed. Its SHA-256 was
`232c5cad39d8eccc1295c0ebbc94c7850f5db57896cf17b8f41051b87df4e8f5`.

## Results

Both commands exited with code 0. The source script exported a SavedModel and
reported:

```text
Saved early_harq_du.tflite successfully.
```

The test script reported:

```text
Raw Model Score:  0.2665
Predicted Class:  0
Model Confidence: 73.35%
```

TensorFlow also emitted CUDA plugin registration errors and converter warnings;
CPU conversion and inference nevertheless completed. The test is a smoke-test
script and does not contain assertions.

## Interpretation

The source builds an untrained, randomly initialized dummy model, so the score
and generated artifact can differ between runs and do not demonstrate model
accuracy. The exported TFLite model is converted from the base model, not the
confidence-gating wrapper. Its output is a raw logit, but the test treats it as
a probability; the printed class and confidence are therefore not validated
predictions or calibrated confidence estimates.
