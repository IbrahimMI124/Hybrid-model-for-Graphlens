"""The original query-level selector controls, with serializable fitted choices."""
import numpy as np

from ..research.evidence_advantage import (
    SELECTOR_NAMES as NAMES, SELECTOR_RULE_CATEGORIES, features, selector_columns, selector_pipeline,
)
from ..research.evidence_inference import summarize_candidates

FAMILIES = ("all", "general", "constants")


def top(prediction, blocked):
    pairs = prediction.candidates
    if not prediction.order_is_ranking:
        pairs = sorted(pairs, key=lambda pair: (-pair[1], pair[0]))
    return next((entity for entity, _ in pairs if entity not in blocked), None)


def _profile(prediction, blocked, backend, general):
    if prediction is None:
        return summarize_candidates([])
    candidates = [(entity, score) for entity, score in prediction.candidates if entity not in blocked]
    profile = summarize_candidates(candidates)
    if candidates:
        entity = candidates[0][0]
        leaders = prediction.metadata.get("leader_ids", {})
        if entity in leaders:
            profile["lead"] = backend().info(leaders[entity])
        profile["lead_rule_count"] = sum(x["count"] for x in prediction.evidence.get(entity, {}).values())
    if general:
        structures = {}
        for entity, _ in candidates:
            for shape, score in prediction.metadata.get("structures", {}).get(entity, {}).items():
                structures[shape] = max(structures.get(shape, 0.), score)
        profile["structures"] = structures
    return profile


def profiles(inputs, masked_queries):
    subset = inputs.rule_subset
    general = (f"general_le{subset[-1]}" if "_le" in subset else "general") if subset != "constants" else None
    constants = None if subset.startswith("general") else "constants"
    train = inputs.features.train.answers
    by_query = dict.fromkeys(masked_queries)
    families = {key: {} for key in by_query}
    for name, role in zip(FAMILIES, (subset, general, constants)):
        for key in by_query:
            prediction = inputs.symbolic(key, role) if role else None
            families[key][name] = _profile(prediction, train.get(key, ()),
                                           lambda: inputs.rules(role), name == "general")
    diag = inputs.features.diag
    for key in by_query:
        blocked = train.get(key, ())
        neural, _ = inputs.predict(key)
        by_query[key] = features(key, families[key], diag.degree[key.known],
                                 diag.frequency[key.relation], len(blocked))
        by_query[key]["complex_top"] = top(neural, blocked)
    return by_query


def fit(profiles_by_query, validation_queries):
    import pandas as pd

    rows, labels = [], []
    for q in validation_queries:
        profile = profiles_by_query[q.model_input]
        if profile["complex_top"] != profile["all_top"]:
            labels.append(int(profile["complex_top"] == q.answer) - int(profile["all_top"] == q.answer))
            rows.append(profile)
    result = {}
    for name in NAMES:
        if len(set(labels)) < 2:
            result[name] = {"fallback": "rules" if labels and labels[0] == -1 else "embedding",
                            "fit_status": "insufficient validation disagreement classes", "n": len(labels)}
            continue
        frame = pd.DataFrame(rows)
        frame[SELECTOR_RULE_CATEGORIES] = frame[SELECTOR_RULE_CATEGORIES].fillna("absent")
        pipeline = selector_pipeline(name).fit(frame, labels)
        xform, model = pipeline.named_steps["columntransformer"], pipeline.named_steps["logisticregression"]
        encoder = xform.named_transformers_["categories"]
        scaler = xform.named_transformers_["numbers"]
        result[name] = {"categories": [values.tolist() for values in encoder.categories_],
                        "mean": scaler.mean_.tolist(), "scale": scaler.scale_.tolist(),
                        "classes": model.classes_.tolist(), "coef": model.coef_.tolist(),
                        "intercept": model.intercept_.tolist(), "n": len(labels), "fit_status": "fitted"}
    return result


def choose(name, model, row):
    if row["complex_top"] == row["all_top"]:
        return "embedding"
    if "fallback" in model:
        return model["fallback"]
    categories, numeric = selector_columns(name)
    bits = [float((row[key] or "absent") == val) for key, values in zip(categories, model["categories"])
            for val in values]
    nums = (np.asarray([row[key] for key in numeric]) - model["mean"]) / model["scale"]
    logits = np.asarray(model["coef"]) @ np.r_[bits, nums] + model["intercept"]
    # Binary logistic stores one log-odds value. Multinomial stores one logit per class.
    if len(logits) == 1:
        logits = np.r_[0., logits]
    margins = dict(zip(model["classes"], logits))
    return "embedding" if margins.get(1, -np.inf) >= margins.get(-1, -np.inf) else "rules"
