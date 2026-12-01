#!/usr/bin/env python3
"""Exportable probability calibration and experimental early-HARQ gating."""

import os

os.environ["TF_USE_LEGACY_KERAS"] = "1"
import tensorflow as tf


class EarlyHarqTFLiteWrapper(tf.Module):
    def __init__(self, base_model, temperature, ack_threshold=0.95, nack_threshold=0.80):
        super().__init__()
        if temperature <= 0:
            raise ValueError("temperature must be positive")
        if not (0.5 < ack_threshold <= 1 and 0.5 < nack_threshold <= 1):
            raise ValueError("confidence thresholds must be in (0.5, 1]")
        self.base_model = base_model
        self.temperature = tf.constant(temperature, dtype=tf.float32)
        self.ack_threshold = tf.constant(ack_threshold, dtype=tf.float32)
        self.nack_threshold = tf.constant(nack_threshold, dtype=tf.float32)

    @tf.function(input_signature=[tf.TensorSpec([1, 8], tf.float32, name="features")])
    def predict_early_harq(self, features):
        logit = self.base_model(features, training=False)
        probability = tf.squeeze(tf.math.sigmoid(logit / self.temperature), axis=-1)
        decision = tf.where(
            probability >= self.ack_threshold,
            tf.constant([1], tf.int32),
            tf.where(
                probability <= 1.0 - self.nack_threshold,
                tf.constant([2], tf.int32),
                tf.constant([0], tf.int32),
            ),
        )
        return {"decision_code": decision, "ack_confidence": probability}
