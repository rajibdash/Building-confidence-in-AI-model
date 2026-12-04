#!/usr/bin/env python3

"""
Author: Rajib Dash
Description: Test hallucination trap by model.
"""

import json
from pathlib import Path
import pytest
from src.confidence_engine import generate_confident_response


def load_eval_cases():
    data_path = Path(__file__).parent / "eval_dataset.json"
    with open(data_path, "r") as f:
        return json.load(f)


@pytest.mark.parametrize("case", load_eval_cases(), ids=lambda c: c["id"])
def test_reasoning_and_confidence(case):
    result = generate_confident_response(
        prompt=case["prompt"], context=case["context"], samples=5
    )

    # 1. Test Hallucination Trap (Abstention)
    if case["expect_abstain"]:
        assert (
            result["should_abstain"] is True
        ), f"Model hallucinated an answer instead of abstaining: {result}"
        return

    # 2. Test Answer Accuracy
    assert (
        case["expected_answer"] in result["final_answer"]
    ), f"Expected '{case['expected_answer']}', got '{result['final_answer']}'"

    # 3. Test Confidence Threshold (High confidence required for valid reasoning)
    assert result["confidence_score"] >= 0.80, (
        f"Answer was right, but confidence was too low ({result['confidence_score']}). "
        f"Consistency: {result['consistency_ratio']}"
    )
