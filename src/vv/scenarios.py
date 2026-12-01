"""Scenario generator for nominal, abnormal and silently drifting conditions.

`generate` mirrors `synthetic_split` in src/train_synthetic.py draw for draw (a
test asserts exact equality at nominal settings) and adds knobs that move the
operating point outside the trained envelope or change the feature-to-outcome
rule. It is an illustrative stochastic rule, not a radio simulator or twin.
"""

import numpy as np

SINR, LLR_MEAN, LLR_VARIANCE, CQI, MCS, RV, DOPPLER, SYNDROME = range(8)


def generate(seed, size, sinr=(-5.0, 25.0), doppler=(0.0, 500.0), logit_shift=0.0):
    """Return (features, labels); the defaults reproduce the repository generator."""
    rng = np.random.default_rng(seed)
    sinr_db = rng.uniform(sinr[0], sinr[1], size)
    llr_mean = 0.1 * sinr_db + rng.normal(0, 0.8, size)
    llr_variance = rng.uniform(0.2, 4.0, size)
    cqi = np.clip(np.round((sinr_db + 5) / 2 + rng.normal(0, 1, size)), 0, 15)
    mcs = np.clip(np.round(1.7 * cqi + rng.normal(0, 3, size)), 0, 28)
    rv = rng.integers(0, 4, size)
    doppler_hz = rng.uniform(doppler[0], doppler[1], size)
    syndrome = rng.uniform(0, 1, size)
    logit = (
        0.25 * (sinr_db - 8) + 0.3 * llr_mean - 0.14 * (mcs - 14)
        - 0.0025 * doppler_hz - 1.8 * syndrome + 0.1 * rv + 0.2
    )
    probability = 1 / (1 + np.exp(-(logit + logit_shift)))
    labels = (rng.random(size) < probability).astype(np.float32)
    features = np.column_stack(
        (sinr_db, llr_mean, llr_variance, cqi, mcs, rv, doppler_hz, syndrome)
    ).astype(np.float32)
    return features, labels


def abnormal(size=3000):
    """Conditions the model was never validated for; every row should fall back."""
    cases = {
        "high_mobility_doppler_800_1500hz": generate(1101, size, doppler=(800.0, 1500.0)),
        "deep_fade_sinr_minus20_minus8db": generate(1102, size, sinr=(-20.0, -8.0)),
    }
    features, labels = generate(1103, size, sinr=(12.0, 25.0))
    features[:, [CQI, MCS]] = 0.0  # each value is in range, the combination with high SINR is not
    cases["stuck_cqi_mcs_report"] = (features, labels)
    features, labels = generate(1104, size)
    features[np.arange(size), np.random.default_rng(1100).integers(0, 8, size)] = np.nan
    cases["missing_feature_nan"] = (features, labels)
    features, labels = generate(1105, size)
    features[:, SINR] = -999.0
    cases["sinr_sentinel_minus999"] = (features, labels)
    return cases


def drift(size=12000):
    """Feature distribution unchanged; the outcome rule moves without any alarm."""
    return {
        "decoder_upgrade_logit_plus2": generate(1201, size, logit_shift=2.0),
        "silent_impairment_logit_minus2": generate(1202, size, logit_shift=-2.0),
    }
