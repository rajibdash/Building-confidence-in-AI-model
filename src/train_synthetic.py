#!/usr/bin/env python3
"""Train, calibrate, evaluate, and export a synthetic early-HARQ demonstration."""

import hashlib
import json
import os
from pathlib import Path

os.environ["TF_USE_LEGACY_KERAS"] = "1"
import numpy as np
import tensorflow as tf

from harqtfwrap import EarlyHarqTFLiteWrapper

ROOT = Path(__file__).resolve().parents[1]
FEATURES = [
    "post_eq_sinr_db", "llr_mean", "llr_variance", "cqi",
    "mcs", "rv_index", "doppler_hz", "early_iteration_syndrome",
]
ACK_THRESHOLD = 0.95
NACK_THRESHOLD = 0.80


def synthetic_split(seed, size):
    """Generate an illustrative stochastic dataset, not a radio simulator."""
    rng = np.random.default_rng(seed)
    sinr = rng.uniform(-5, 25, size)
    llr_mean = 0.1 * sinr + rng.normal(0, 0.8, size)
    llr_variance = rng.uniform(0.2, 4.0, size)
    cqi = np.clip(np.round((sinr + 5) / 2 + rng.normal(0, 1, size)), 0, 15)
    mcs = np.clip(np.round(1.7 * cqi + rng.normal(0, 3, size)), 0, 28)
    rv = rng.integers(0, 4, size)
    doppler = rng.uniform(0, 500, size)
    syndrome = rng.uniform(0, 1, size)
    logit = (
        0.25 * (sinr - 8) + 0.3 * llr_mean - 0.14 * (mcs - 14)
        - 0.0025 * doppler - 1.8 * syndrome + 0.1 * rv + 0.2
    )
    probability = 1 / (1 + np.exp(-logit))
    labels = (rng.random(size) < probability).astype(np.float32)
    features = np.column_stack(
        (sinr, llr_mean, llr_variance, cqi, mcs, rv, doppler, syndrome)
    ).astype(np.float32)
    return features, labels


def nll(logits, labels):
    logits = np.asarray(logits, dtype=np.float64).reshape(-1)
    labels = np.asarray(labels, dtype=np.float64).reshape(-1)
    return float(np.mean(np.logaddexp(0, logits) - labels * logits))


def fit_temperature(logits, labels):
    """Minimize held-out NLL over log-temperature in [-4, 4]."""
    left, right = -4.0, 4.0
    ratio = (np.sqrt(5.0) - 1.0) / 2.0
    a = right - ratio * (right - left)
    b = left + ratio * (right - left)
    for _ in range(120):
        if nll(logits / np.exp(a), labels) < nll(logits / np.exp(b), labels):
            right, b = b, a
            a = right - ratio * (right - left)
        else:
            left, a = a, b
            b = left + ratio * (right - left)
    return float(np.exp((left + right) / 2))


def probabilities(logits):
    logits = np.clip(np.asarray(logits, dtype=np.float64).reshape(-1), -80, 80)
    return 1 / (1 + np.exp(-logits))


def evaluate(logits, labels):
    p = probabilities(logits)
    labels = np.asarray(labels).reshape(-1)
    bins = []
    ece = 0.0
    for index in range(10):
        mask = (p >= index / 10) & (p < (index + 1) / 10 if index < 9 else p <= 1)
        count = int(mask.sum())
        mean_probability = float(p[mask].mean()) if count else None
        ack_frequency = float(labels[mask].mean()) if count else None
        if count:
            ece += count / len(p) * abs(mean_probability - ack_frequency)
        bins.append({
            "lower": index / 10, "upper": (index + 1) / 10, "count": count,
            "mean_probability": mean_probability, "ack_frequency": ack_frequency,
        })
    ack = p >= ACK_THRESHOLD
    nack = p <= 1 - NACK_THRESHOLD
    return {
        "samples": len(p),
        "ack_labels": int(labels.sum()),
        "negative_log_likelihood": nll(logits, labels),
        "brier_score": float(np.mean((p - labels) ** 2)),
        "expected_calibration_error_10_bins": float(ece),
        "accuracy_at_0_5": float(np.mean((p >= 0.5) == labels)),
        "reliability_bins": bins,
        "experimental_gating": {
            "early_ack": int(ack.sum()),
            "false_ack": int(np.sum(ack & (labels == 0))),
            "early_nack": int(nack.sum()),
            "false_nack": int(np.sum(nack & (labels == 1))),
            "fallback": int((~(ack | nack)).sum()),
        },
    }


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    tf.keras.utils.set_random_seed(2026)
    tf.config.experimental.enable_op_determinism()
    split_specs = {"train": (1001, 20000), "calibration": (1002, 6000), "test": (1003, 6000)}
    splits = {name: synthetic_split(seed, size) for name, (seed, size) in split_specs.items()}
    data_dir, model_dir = ROOT / "data", ROOT / "models"
    data_dir.mkdir(exist_ok=True)
    model_dir.mkdir(exist_ok=True)
    dataset_path = data_dir / "synthetic_harq.npz"
    np.savez_compressed(dataset_path, **{
        f"{name}_{kind}": value
        for name, pair in splits.items()
        for kind, value in zip(("features", "labels"), pair)
    })

    train_x, train_y = splits["train"]
    model = tf.keras.Sequential([
        tf.keras.layers.InputLayer(input_shape=(8,)),
        tf.keras.layers.Normalization(
            mean=train_x.mean(axis=0), variance=train_x.var(axis=0)
        ),
        tf.keras.layers.Dense(
            24, activation="relu", kernel_initializer=tf.keras.initializers.GlorotUniform(seed=2026)
        ),
        tf.keras.layers.Dense(
            12, activation="relu", kernel_initializer=tf.keras.initializers.GlorotUniform(seed=2027)
        ),
        tf.keras.layers.Dense(1, kernel_initializer=tf.keras.initializers.GlorotUniform(seed=2028)),
    ])
    model.compile(
        optimizer=tf.keras.optimizers.Adam(learning_rate=0.001),
        loss=tf.keras.losses.BinaryCrossentropy(from_logits=True),
    )
    history = model.fit(train_x, train_y, epochs=20, batch_size=256, verbose=2)
    base_path = model_dir / "synthetic_harq_base.keras"
    model.save(base_path)

    calibration_x, calibration_y = splits["calibration"]
    calibration_logits = model(calibration_x, training=False).numpy().reshape(-1)
    temperature = fit_temperature(calibration_logits, calibration_y)
    test_x, test_y = splits["test"]
    test_logits = model(test_x, training=False).numpy().reshape(-1)
    wrapper = EarlyHarqTFLiteWrapper(model, temperature, ACK_THRESHOLD, NACK_THRESHOLD)
    concrete = wrapper.predict_early_harq.get_concrete_function()
    converter = tf.lite.TFLiteConverter.from_concrete_functions([concrete], wrapper)
    tflite_path = model_dir / "early_harq_du.tflite"
    tflite_path.write_bytes(converter.convert())

    interpreter = tf.lite.Interpreter(model_path=str(tflite_path))
    interpreter.allocate_tensors()
    runner = interpreter.get_signature_runner()
    outputs = [runner(features=row[None, :]) for row in test_x]
    tflite_probabilities = np.array([output["ack_confidence"][0] for output in outputs])
    decisions = np.array([output["decision_code"][0] for output in outputs])
    expected_probabilities = probabilities(test_logits / temperature)
    max_error = float(np.max(np.abs(tflite_probabilities - expected_probabilities)))
    expected_decisions = np.where(
        expected_probabilities >= ACK_THRESHOLD, 1,
        np.where(expected_probabilities <= 1 - NACK_THRESHOLD, 2, 0),
    )
    decision_mismatches = int(np.sum(decisions != expected_decisions))
    if max_error > 1e-5 or decision_mismatches:
        raise RuntimeError("Exported TFLite output does not match the calibrated model")
    clipped = np.clip(tflite_probabilities.astype(np.float64), 1e-7, 1 - 1e-7)
    tflite_logits = np.log(clipped) - np.log1p(-clipped)

    report = {
        "purpose": "Synthetic demonstration only; not validated for real networks.",
        "feature_order": FEATURES,
        "label": "1 = synthetic ACK, 0 = synthetic NACK",
        "split_seeds_and_sizes": {
            name: {"seed": seed, "samples": size} for name, (seed, size) in split_specs.items()
        },
        "training": {
            "seed": 2026, "epochs": 20, "batch_size": 256, "optimizer": "Adam",
            "learning_rate": 0.001, "final_training_loss": float(history.history["loss"][-1]),
        },
        "calibration": {
            "method": "temperature scaling minimizing calibration-set NLL",
            "temperature": temperature,
            "uncalibrated": evaluate(calibration_logits, calibration_y),
            "calibrated": evaluate(calibration_logits / temperature, calibration_y),
        },
        "test": {
            "uncalibrated": evaluate(test_logits, test_y),
            "calibrated": evaluate(test_logits / temperature, test_y),
            "tflite_calibrated": evaluate(tflite_logits, test_y),
            "tflite_max_probability_difference": max_error,
            "tflite_decision_mismatches": decision_mismatches,
        },
        "experimental_thresholds": {
            "ack_probability_at_least": ACK_THRESHOLD,
            "nack_probability_at_least": NACK_THRESHOLD,
        },
        "sha256": {
            "data/synthetic_harq.npz": sha256(dataset_path),
            "models/synthetic_harq_base.keras": sha256(base_path),
            "models/early_harq_du.tflite": sha256(tflite_path),
        },
        "versions": {"tensorflow": tf.__version__, "numpy": np.__version__},
    }
    report_path = model_dir / "synthetic_harq_metrics.json"
    report_path.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n")
    print(f"Saved dataset, model, calibrated TFLite model and metrics; temperature={temperature:.6f}")


if __name__ == "__main__":
    main()
