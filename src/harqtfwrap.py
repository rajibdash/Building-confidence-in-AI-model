
#!/usr/bin/env python3
import os
from pathlib import Path

os.environ["TF_USE_LEGACY_KERAS"] = "1"
import tensorflow as tf

class EarlyHarqTFLiteWrapper(tf.Module):

  def __init__(
      self,
      base_model,
      temperature=1.4,
      ack_threshold=0.95,  # Very strict: prevents costly False ACKs
      nack_threshold=0.80,
  ):  # Moderate: early retransmission is safer
    super().__init__()
    self.base_model = base_model
    self.temperature = tf.constant(temperature, dtype=tf.float32)
    self.ack_threshold = tf.constant(ack_threshold, dtype=tf.float32)
    self.nack_threshold = tf.constant(nack_threshold, dtype=tf.float32)

  @tf.function(
      input_signature=[
          # Static batch size (e.g., 1 UE per TTI slot, or fixed max UEs per slot)
          # Features: [Post-Eq SINR, LLR Mean, LLR Variance, CQI, MCS, RV_Index, Doppler, Early_Iteration_Syndrome]
          tf.TensorSpec(shape=[1, 8], dtype=tf.float32)
      ]
  )
  def predict_early_harq(self, phy_mac_features):
    # 1. Forward pass -> single raw logit (positive = ACK, negative = NACK)
    logit = self.base_model(phy_mac_features, training=False)

    # 2. Temperature scaling + Sigmoid (single ops, fast on TFLite/XNNPACK)
    calibrated_prob_ack = tf.math.sigmoid(logit / self.temperature)
    calibrated_prob_ack = tf.squeeze(calibrated_prob_ack, axis=-1)

    # 3. Asymmetric Confidence Gating
    # Decision codes: 0 = Uncertain (Wait for full CRC), 1 = Confident Early ACK, 2 = Confident Early NACK
    is_confident_ack = calibrated_prob_ack >= self.ack_threshold
    is_confident_nack = calibrated_prob_ack <= (1.0 - self.nack_threshold)

    decision_code = tf.where(
        is_confident_ack,
        tf.constant([1], dtype=tf.int32),
        tf.where(
            is_confident_nack,
            tf.constant([2], dtype=tf.int32),
            tf.constant([0], dtype=tf.int32),
        ),
    )

    return {
        "decision_code": decision_code,  # int32: 0=Fallback, 1=Early_ACK, 2=Early_NACK
        "ack_confidence": calibrated_prob_ack,  # float32: [0.0, 1.0]
    }


# --- Build & Convert to TFLite for Edge/DU ---

# 1. Dummy Early-HARQ Base Model (outputs 1 raw logit, NO sigmoid layer)
base_model = tf.keras.Sequential([
    tf.keras.layers.InputLayer(input_shape=(8,)),
    tf.keras.layers.Dense(24, activation="relu"),
    tf.keras.layers.Dense(12, activation="relu"),
    tf.keras.layers.Dense(1),  # Raw logit
])

# 2. Wrap with Asymmetric Confidence Gating
wrapper = EarlyHarqTFLiteWrapper(
    base_model=base_model,
    temperature=1.4,
    ack_threshold=0.95,   # Require >= 95% confidence to issue an Early ACK
    nack_threshold=0.80,  # Require >= 80% confidence to trigger Early NACK
)

# 3. Convert to TFLite with standard optimizations (FP16 or Dynamic Range for DU CPU/SIMD)
concrete_func = wrapper.predict_early_harq.get_concrete_function()
converter = tf.lite.TFLiteConverter.from_concrete_functions(
    [concrete_func], wrapper
)
converter.optimizations = [tf.lite.Optimize.DEFAULT]

# tflite_model = converter.convert()


# Export using Keras 3's SavedModel exporter
model_dir = Path(__file__).resolve().parents[1] / "models"
model_dir.mkdir(exist_ok=True)
saved_model_dir = model_dir / "saved_model_dir"
base_model.export(str(saved_model_dir))

# Convert from the exported directory
converter = tf.lite.TFLiteConverter.from_saved_model(str(saved_model_dir))
tflite_model = converter.convert()

with open(model_dir / "early_harq_du.tflite", "wb") as f:
  f.write(tflite_model)
print("Saved early_harq_du.tflite successfully.")