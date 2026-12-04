#!/usr/bin/env python3

"""
Author: Rajib Dash
Description: Model confidence engine
"""

from collections import Counter
import json
import os
from openai import OpenAI
from pydantic import BaseModel, Field

# Initialize client (expects OPENAI_API_KEY in environment variables)
client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))


# 1. Enforce Structured Output to separate reasoning from the final answer
class ReasoningResponse(BaseModel):
    step_by_step_reasoning: list[str] = Field(
        description=(
            "Logical steps taken to solve the problem. Must rely strictly on"
            " provided facts."
        )
    )
    final_answer: str = Field(
        description=(
            "The concise final answer, or 'ABSTAIN' if facts are insufficient."
        )
    )
    self_assessed_certainty: float = Field(
        description=(
            "Model's internal certainty from 0.0 to 1.0 based on evidence"
            " completeness."
        )
    )


def generate_confident_response(
    prompt: str, context: str = "", samples: int = 5, model: str = "gpt-4o-mini"
) -> dict:
    """Alleviates hallucinations using Chain-of-Thought + Self-Consistency voting,

    and calculates an empirical confidence score.
    """
    system_instruction = (
        "You are a rigorous reasoning engine. Follow these rules strictly:\n"
        "1. Rely ONLY on the provided context and established logic.\n"
        "2. Break your thought process into clear, verifiable steps.\n"
        "3. If the context does not contain enough information to reach a certain "
        "conclusion, set final_answer to 'ABSTAIN'. Never guess or extrapolate."
    )

    user_content = f"Context:\n{context}\n\nQuestion:\n{prompt}"

    sampled_answers = []
    reasoning_traces = []
    self_scores = []

    # 2. Sample multiple reasoning paths (Self-Consistency)
    for _ in range(samples):
        completion = client.beta.chat.completions.parse(
            model=model,
            messages=[
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": user_content},
            ],
            temperature=0.4,  # Slight variance to test reasoning stability
            response_format=ReasoningResponse,
        )

        parsed: ReasoningResponse = completion.choices[0].message.parsed
        normalized_ans = parsed.final_answer.strip().lower()

        sampled_answers.append(normalized_ans)
        reasoning_traces.append(parsed.step_by_step_reasoning)
        self_scores.append(parsed.self_assessed_certainty)

    # 3. Calculate Agreement (Empirical Confidence)
    vote_counts = Counter(sampled_answers)
    most_common_answer, top_count = vote_counts.most_common(1)[0]

    consistency_score = top_count / samples
    avg_self_certainty = sum(self_scores) / samples

    # Combined Confidence Score (weighted heavily toward empirical consistency)
    final_confidence = round(
        (0.75 * consistency_score) + (0.25 * avg_self_certainty), 3
    )

    # Pick the reasoning trace that matches the winning answer
    best_trace = next(
        trace
        for ans, trace in zip(sampled_answers, reasoning_traces)
        if ans == most_common_answer
    )

    return {
        "final_answer": most_common_answer,
        "confidence_score": final_confidence,
        "consistency_ratio": f"{top_count}/{samples}",
        "reasoning_steps": best_trace,
        "should_abstain": (
            most_common_answer == "abstain" or final_confidence < 0.70
        ),
    }
