#!/usr/bin/env python3
"""Checks for the synthetic model and its exported TFLite interface."""

import json
import os
from pathlib import Path
import sys
import unittest

os.environ["TF_USE_LEGACY_KERAS"] = "1"
import numpy as np
import tensorflow as tf

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from harqtfwrap import EarlyHarqTFLiteWrapper
from train_synthetic import fit_temperature, nll, sha256, synthetic_split


class SyntheticHarqTests(unittest.TestCase):
    def test_temperature_fit_reduces_calibration_loss(self):
        logits = np.array([4.0, 4.0, -4.0, -4.0])
        labels = np.array([1.0, 0.0, 0.0, 1.0])
        temperature = fit_temperature(logits, labels)
        self.assertGreater(temperature, 0)
        self.assertLess(nll(logits / temperature, labels), nll(logits, labels))

    def test_gating(self):
        model = tf.keras.Sequential([
            tf.keras.layers.InputLayer(input_shape=(8,)),
            tf.keras.layers.Dense(1, use_bias=False, kernel_initializer="ones"),
        ])
        wrapper = EarlyHarqTFLiteWrapper(model, temperature=1.0)
        for value, expected in [(10.0, 1), (-10.0, 2), (0.0, 0)]:
            output = wrapper.predict_early_harq(
                tf.constant([[value, 0, 0, 0, 0, 0, 0, 0]], tf.float32)
            )
            self.assertEqual(int(output["decision_code"][0]), expected)

    def test_dataset_and_artifact_provenance(self):
        metadata = json.loads((ROOT / "models/synthetic_harq_metrics.json").read_text())
        for path, digest in metadata["sha256"].items():
            self.assertEqual(sha256(ROOT / path), digest)
        with np.load(ROOT / "data/synthetic_harq.npz") as data:
            for name, spec in metadata["split_seeds_and_sizes"].items():
                features, labels = synthetic_split(spec["seed"], spec["samples"])
                np.testing.assert_array_equal(data[f"{name}_features"], features)
                np.testing.assert_array_equal(data[f"{name}_labels"], labels)

    def test_tflite_matches_trained_calibrated_model(self):
        metadata = json.loads((ROOT / "models/synthetic_harq_metrics.json").read_text())
        model = tf.keras.models.load_model(ROOT / "models/synthetic_harq_base.keras")
        with np.load(ROOT / "data/synthetic_harq.npz") as data:
            features = data["test_features"][:32]
        interpreter = tf.lite.Interpreter(model_path=str(ROOT / "models/early_harq_du.tflite"))
        interpreter.allocate_tensors()
        runner = interpreter.get_signature_runner()
        temperature = metadata["calibration"]["temperature"]
        expected = tf.math.sigmoid(model(features, training=False).numpy().reshape(-1) / temperature).numpy()
        actual = np.array([runner(features=row[None, :])["ack_confidence"][0] for row in features])
        np.testing.assert_allclose(actual, expected, rtol=1e-5, atol=1e-6)
        self.assertTrue(np.all((actual >= 0) & (actual <= 1)))
        for row, probability in zip(features, actual):
            result = runner(features=row[None, :])
            expected_decision = 1 if probability >= 0.95 else 2 if probability <= 0.20 else 0
            self.assertEqual(int(result["decision_code"][0]), expected_decision)


if __name__ == "__main__":
    unittest.main()
