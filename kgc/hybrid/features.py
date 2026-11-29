"""Features defined for each candidate in the shared training vocabulary."""
from dataclasses import dataclass
from collections import Counter
import numpy as np

from ..diagnostics import GraphDiagnostics
from ..evaluation import FilterIndex, ModelQuery

FAMILIES = ("general", "constant", "prior")
RULE_FIELDS = ("count", "confidence", "support", "length")
FEATURES = (
    "neural_score", "neural_scaled", "neural_rr", "neural_margin",
    "rule_score", "rule_scaled", "rule_rr", "rule_margin", "rule_supported",
    "candidate_degree", "relation_side_frequency",
    *(f"{family}_{field}" for family in FAMILIES for field in RULE_FIELDS),
    "rule_rr_x_symmetry", "rule_rr_x_inverse", "rule_rr_x_subsumption",
    "rule_rr_x_composition", "rule_rr_x_composition_available",
    "neural_scaled_x_known_degree", "neural_scaled_x_relation_frequency",
    "neural_scaled_x_multiplicity", "rule_rr_x_cardinality", "rule_rr_x_head",
    "rule_rr_x_neural_top_gap", "neural_scaled_x_rule_competition",
)


def aligned(prediction, entity_ids):
    ids = [entity for entity, _ in prediction.candidates]
    if len(set(ids)) != len(ids) or any(entity not in entity_ids for entity in ids):
        raise ValueError("Duplicate or out-of-universe candidate")
    scores = np.asarray([score for _, score in prediction.candidates], dtype=np.float64)
    if not np.isfinite(scores).all():
        raise ValueError("Candidate scores must be finite")
    return np.asarray([entity_ids[entity] for entity in ids], dtype=np.intp), scores


def minmax(scores):
    low, high = scores.min(), scores.max()
    if high == low:
        return np.zeros_like(scores)
    # Scaling first also handles finite scores whose difference would overflow.
    scale = max(abs(low), abs(high))
    values = scores / scale
    return (values - values.min()) / (values.max() - values.min())


@dataclass
class Candidates:
    neural: np.ndarray
    neural_order: np.ndarray
    neural_rank: np.ndarray
    rule: np.ndarray
    rule_rank: np.ndarray
    rule_complete: bool
    rule_metadata: dict


class FeatureBuilder:
    def __init__(self, graph, composition_budget=2_000_000, diagnostics=None):
        self.graph = graph
        self.tie_order = np.argsort(graph.entities)
        self.diag = diagnostics if diagnostics is not None else GraphDiagnostics(graph)
        self.pattern_skips = []
        if diagnostics is None:
            self.pattern_skips = [r for r in self.diag.patterns(composition_budget)
                                  if r.get("status") == "skipped_budget"]
        self.train = FilterIndex(graph.triples)
        self.degree = np.log1p([self.diag.degree[e] for e in graph.entities])
        endpoints = Counter((r, direction, entity)
                            for h, r, t in graph.triples
                            for direction, entity in (("head", h), ("tail", t)))
        self.side = {key: np.log1p([endpoints[*key, e] for e in graph.entities])
                     for key in ((r, d) for r in graph.relations for d in ("head", "tail"))}

    def align(self, neural, symbolic):
        ids = self.graph.entity_to_id
        n, ns = aligned(neural, ids)
        if not neural.full_ranking or len(n) != len(ids):
            raise ValueError("Fusion requires full-universe ComplEx scores")
        if not symbolic.order_is_ranking:
            raise ValueError("Expected AnyBURL's native candidate order")
        r, rs = aligned(symbolic, ids)
        if np.any(rs < 0) or np.any(rs[:-1] < rs[1:]):
            raise ValueError("Invalid native adjusted rule scores")
        dense = np.empty_like(ns)
        dense[n] = ns
        order = self.tie_order[np.argsort(-dense[self.tie_order], kind="stable")]
        # Average neural ranks preserve ties in the score and rank fusions.
        _, counts = np.unique(dense[order], return_counts=True)
        counts = counts[::-1]
        ranks = np.empty(len(ids))
        ranks[order] = np.repeat(np.cumsum(counts) - (counts - 1) / 2, counts)
        rule, rule_rank = np.zeros(len(ids)), np.zeros(len(ids), dtype=np.intp)
        rule[r] = rs
        rule_rank[r] = np.arange(1, len(r) + 1)
        return Candidates(dense, order, ranks, rule, rule_rank,
                          symbolic.exhaustive_support, symbolic.evidence)

    def matrix(self, query, batch):
        if not isinstance(query, ModelQuery):
            raise TypeError("Candidate features require a masked ModelQuery")
        ns = minmax(batch.neural)
        ss = batch.rule / batch.rule.max() if batch.rule.max() else batch.rule.copy()
        support = batch.rule_rank > 0
        rr = np.divide(1., batch.rule_rank, out=np.zeros_like(ss), where=support)
        general = np.zeros((len(ns), len(FAMILIES) * len(RULE_FIELDS)))
        for entity, summaries in batch.rule_metadata.items():
            i = self.graph.entity_to_id[entity]
            if not support[i]:
                raise ValueError("Rule attribution for a candidate absent from the native list")
            for family, summary in summaries.items():
                start = FAMILIES.index(family) * len(RULE_FIELDS)
                general[i, start:start + 4] = (np.log1p(summary["count"]), summary["confidence"],
                                               np.log1p(summary["support"]), summary["length"])
        stats = self.diag.relation_stats[query.relation]
        cs = stats["heads_per_tail" if query.direction == "head" else "tails_per_head"]
        gap = ns[batch.neural_order[0]] - ns[batch.neural_order[1]] if len(ns) > 1 else 0.
        competition = np.log1p(np.count_nonzero(support & (batch.rule >= batch.rule.max() - .05)))
        return np.column_stack((
            batch.neural, ns, 1. / batch.neural_rank, ns - ns.max(),
            batch.rule, ss, rr, (ss - ss.max()) * support, support,
            self.degree, self.side[query.relation, query.direction], general,
            rr * (stats["symmetry_strength"] or 0.), rr * (stats["best_inverse_strength"] or 0.),
            rr * (stats["best_subsumption_strength"] or 0.), rr * (stats["best_composition_strength"] or 0.),
            rr * (stats["best_composition_strength"] is not None),
            ns * self.degree[self.graph.entity_to_id[query.known]],
            ns * np.log1p(stats["relation_frequency"]),
            ns * np.log1p(len(self.train.answers.get(query, ()))),
            rr * np.log1p(cs), rr * (query.direction == "head"), rr * gap, ns * competition,
        ))
