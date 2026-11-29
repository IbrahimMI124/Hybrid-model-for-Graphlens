"""Weighted scores, reciprocal ranks and a linear candidate score."""
import numpy as np

from ..evaluation import ModelQuery, Prediction
from .features import FEATURES, minmax


def scores(model, batch, matrix=None):
    kind = model["kind"]
    if kind == "learned":
        return (matrix / np.asarray(model["scale"])) @ np.asarray(model["weights"])
    alpha = model["alpha"]
    supported = batch.rule_rank > 0
    if kind == "weighted":
        neural = minmax(batch.neural)
        rule = batch.rule / batch.rule.max() if batch.rule.max() else batch.rule.copy()
    elif kind == "rrf":
        k = model["k"]
        neural = 1. / (k + batch.neural_rank)
        rule = np.divide(1., k + batch.rule_rank, out=np.zeros_like(neural), where=supported)
    else:
        raise ValueError(f"Unknown fusion method {kind}")
    return alpha * neural + (1 - alpha) * rule if supported.any() else neural


class Hybrid:
    def __init__(self, inputs, model, *, allow_incomplete=False):
        self.inputs, self.model = inputs, model
        self.graph = inputs.graph
        self.allow_incomplete = allow_incomplete

    def prediction(self, query, neural, symbolic, batch=None):
        if not isinstance(query, ModelQuery):
            raise TypeError("Hybrid inference requires a masked ModelQuery")
        builder = self.inputs.features
        if batch is None:
            batch = builder.align(neural, symbolic)
        if not batch.rule_complete and not self.allow_incomplete:
            raise ValueError("Primary hybrid evaluation requires certified symbolic support")
        matrix = builder.matrix(query, batch) if self.model["kind"] == "learned" else None
        values = scores(self.model, batch, matrix)
        if not np.isfinite(values).all():
            raise ValueError("Nonfinite fused scores")
        # The evaluator uses average-score ties. Displayed ties use entity ID order.
        return Prediction(list(zip(self.graph.entities, values.tolist())), full_ranking=True,
                          evidence=symbolic.evidence,
                          metadata={"method": self.model["kind"],
                                    "symbolic_support_certified": batch.rule_complete,
                                    "score_type": "raw fusion score", "probability": False})

    def predict(self, query):
        if not isinstance(query, ModelQuery):
            raise TypeError("Hybrid inference requires a masked ModelQuery")
        return self.prediction(query, *self.inputs.predict(query))

    def score_triples(self, triples):
        from collections import defaultdict
        requests = defaultdict(list)
        for i, (h, r, t) in enumerate(triples):
            requests[ModelQuery(h, r, "tail")].append((i, t))
            requests[ModelQuery(t, r, "head")].append((i, h))
        totals = np.zeros(len(triples))
        for query, rows in requests.items():
            values = dict(self.predict(query).candidates)
            for index, target in rows:
                totals[index] += values[target] / 2
        return totals, np.ones(len(triples), dtype=bool)


def check_model(model):
    kind = model.get("kind")
    if kind == "learned":
        scale, weights = np.asarray(model["scale"]), np.asarray(model["weights"])
        if (model["features"] != list(FEATURES) or scale.shape != (len(FEATURES),)
                or weights.shape != scale.shape or not np.isfinite(weights).all()
                or not np.isfinite(scale).all() or np.any(scale <= 0)):
            raise ValueError("Invalid serialized reranker")
    elif kind in ("weighted", "rrf"):
        if not 0 <= model["alpha"] <= 1 or (kind == "rrf" and not 0 < model["k"] < np.inf):
            raise ValueError("Invalid serialized fusion parameters")
    else:
        raise ValueError(f"Unknown fusion method {kind}")
    return model
