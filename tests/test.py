#!/usr/bin/env python3
import os
from pathlib import Path

os.environ["TF_USE_LEGACY_KERAS"] = "1"

import numpy as np
import tensorflow as tf

# 1. Load the TFLite model and allocate tensors
model_path = Path(__file__).resolve().parents[1] / "models" / "early_harq_du.tflite"
interpreter = tf.lite.Interpreter(model_path=str(model_path))
interpreter.allocate_tensors()

# 2. Get input and output tensor details
input_details = interpreter.get_input_details()
output_details = interpreter.get_output_details()

# 3. Create sample input matching shape=(1, 8) and dtype=float32
# Replace these 8 values with real test features from your dataset
sample_input = np.array([[0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8]], dtype=np.float32)

# 4. Run inference
interpreter.set_tensor(input_details[0]['index'], sample_input)
interpreter.invoke()

# 5. Extract and interpret the raw output
raw_output = interpreter.get_tensor(output_details[0]['index'])[0][0]

# Note: If your final layer did NOT use a sigmoid activation (outputs raw logits),
# uncomment the line below to convert logits into a 0-1 probability:
# raw_output = 1 / (1 + np.exp(-raw_output))

predicted_class = 1 if raw_output >= 0.5 else 0
confidence = raw_output if predicted_class == 1 else (1.0 - raw_output)

print(f"Raw Model Score:  {raw_output:.4f}")
print(f"Predicted Class:  {predicted_class}")
print(f"Model Confidence: {confidence * 100:.2f}%")


