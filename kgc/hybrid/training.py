"""Fit and select fusion on held-out validation facts using grouped folds."""
from collections import Counter, defaultdict
from hashlib import sha256
import json
import numpy as np

from ..evaluation import queries
from .features import FEATURES
from .fusion import scores


def query_key(query):
    return (query.known, query.relation, query.direction)


def validation_folds(positives, negatives=(), n_folds=4):
    """Connected components keep both directions and every repeated input together."""
    parent = {}

    def root(key):
        parent.setdefault(key, key)
        while parent[key] != key:
            parent[key] = parent[parent[key]]
            key = parent[key]
        return key

    for triples in (positives, negatives):
        q = iter(queries(triples, "valid"))
        for first, second in zip(q, q):
            a, b = sorted((root(query_key(first.model_input)), root(query_key(second.model_input))))
            parent[b] = a
    components = defaultdict(list)
    for key in parent:
        components[root(key)].append(key)
    if len(components) < n_folds:
        raise ValueError(f"Validation has only {len(components)} independent query components for {n_folds} folds")
    counts = [Counter() for _ in range(2)]
    for triples, counter in zip((positives, negatives), counts):
        for q in queries(triples, "valid"):
            if q.direction == "head":
                counter[root(query_key(q.model_input))] += 1
    fold_weights = [0] * n_folds
    result = {}
    for component in sorted(components, key=lambda key: (-counts[0][key], -counts[1][key], key)):
        fold = min(range(n_folds), key=lambda i: (fold_weights[i], i))
        fold_weights[fold] += counts[0][component] + counts[1][component]
        result.update((key, fold) for key in components[component])
    return result


def _pairs(query, batch, positives, blocked, hard, uniform):
    # Sample from masked candidate order and a stable query-key RNG. Label
    # exclusions happen afterward, with no resampling against withheld data.
    symbolic = np.where(batch.rule_rank > 0, batch.rule_rank, len(batch.rule_rank) + 1)
    supported = np.count_nonzero(batch.rule_rank)
    query_seed = int.from_bytes(sha256(json.dumps(query_key(query)).encode()).digest()[:8], "big")
    rng = np.random.default_rng(query_seed)
    sampled = np.r_[batch.neural_order[:hard], np.argsort(symbolic, kind="stable")[:min(hard, supported)],
                    rng.choice(len(symbolic), min(uniform, len(symbolic)), replace=False)]
    return np.setdiff1d(sampled, np.r_[positives, blocked])


def _fit(fold_blocks, strength):
    from scipy.optimize import minimize
    from scipy.special import expit

    x = np.concatenate([b[0] for b in fold_blocks], axis=0)
    weight = np.concatenate([b[1] for b in fold_blocks])
    weight = weight / weight.sum()
    scale = np.sqrt(np.einsum("ij,i,ij->j", x, weight, x))
    scale[scale < 1e-12] = 1.
    x /= scale

    def objective(w):
        margin = x @ w
        return (weight @ np.logaddexp(0, -margin) + .5 * strength * (w @ w),
                x.T @ (-weight * expit(-margin)) + strength * w)

    result = minimize(objective, np.zeros(len(FEATURES)), jac=True, method="L-BFGS-B",
                      options={"maxiter": 300})
    if not result.success or not np.isfinite(result.x).all():
        raise RuntimeError(f"Reranker failed to converge: {result.message}")
    return {"kind": "learned", "features": list(FEATURES), "scale": scale.tolist(),
            "weights": result.x.tolist(), "l2": strength}


def fit_hybrid(inputs, positives, negatives=(), *, folds=4, hard=32, uniform=32,
               alphas=(.25, .5, .75, 1.), rank_constants=(10., 60.),
               strengths=(.01, .1, 1.), allow_incomplete=False):
    """This API accepts validation positives and optional validation calibration triples."""
    if folds < 2 + bool(negatives) or min(hard, uniform) < 1:
        raise ValueError("Need at least two ranking folds and positive sampling budgets")
    if not alphas or not rank_constants or not strengths or any(
        not np.isfinite(n) or n <= 0 for n in (*rank_constants, *strengths)
    ) or any(not 0 <= a <= 1 for a in alphas):
        raise ValueError("Invalid fusion search grid")
    graph = inputs.graph
    ids = graph.entity_to_id
    assignment = validation_folds(positives, negatives, folds)
    calibration = None
    if negatives:
        labels = [Counter(assignment[query_key(q.model_input)]
                          for q in queries(triples, "valid") if q.direction == "head")
                  for triples in (positives, negatives)]
        feasible = [i for i in range(folds) if all(counts[i] for counts in labels)]
        if not feasible:
            raise ValueError("No grouped calibration holdout contains both validation classes")
        calibration = min(feasible, key=lambda i: (sum(c[i] for c in labels), i))

    val_answers = defaultdict(set)
    for q in queries(positives, "valid"):
        val_answers[q.model_input].add(ids[q.answer])
    chunks = defaultdict(list)
    training = inputs.features.train.answers
    for query, answers in val_answers.items():
        fold = assignment[query_key(query)]
        if fold == calibration:
            continue
        batch = inputs.features.align(*inputs.predict(query))
        if not batch.rule_complete and not allow_incomplete:
            raise ValueError("Validation requires certified symbolic support")
        matrix = inputs.features.matrix(query, batch)
        pos = np.array(sorted(answers), dtype=np.intp)
        blocked = np.array([ids[x] for x in training.get(query, ())], dtype=np.intp)
        negative = _pairs(query, batch, pos, blocked, hard, uniform)
        if len(negative):
            differences = (matrix[pos, None, :] - matrix[negative, :]).reshape(-1, len(FEATURES))
            chunks[fold].append((differences, np.full(len(differences), 1. / len(differences))))
    ranking_folds = sorted(set(range(folds)) - {calibration})
    if any(not chunks[fold] for fold in ranking_folds):
        raise ValueError("A validation ranking fold has no eligible training pairs")
    blocks = {fold: tuple(np.concatenate(items, axis=0) for items in zip(*chunks[fold]))
              for fold in ranking_folds}
    del chunks

    fixed = ([{"kind": "weighted", "alpha": a} for a in alphas] +
             [{"kind": "rrf", "alpha": a, "k": k} for k in rank_constants for a in alphas])
    n_scores = len(fixed) + len(strengths)
    hits = np.zeros(n_scores, dtype=int)
    counts = Counter()
    order = inputs.features.tie_order
    for held in ranking_folds:
        learners = [_fit([blocks[fold] for fold in ranking_folds if fold != held], l2)
                    for l2 in strengths]
        for query, answers in val_answers.items():
            if assignment[query_key(query)] != held:
                continue
            batch = inputs.features.align(*inputs.predict(query))
            matrix = inputs.features.matrix(query, batch)
            blocked = np.array([ids[e] for e in training.get(query, ())], dtype=np.intp)
            for i, model in enumerate(fixed + learners):
                ranking = scores(model, batch, matrix)
                ranking[blocked] = -np.inf
                hits[i] += int(int(order[np.argmax(ranking[order])]) in answers)
            counts[held] += 1
    if not all(counts[fold] for fold in ranking_folds):
        raise ValueError("Empty validation scoring fold")

    candidates = fixed + [{"kind": "learned", "l2": l2} for l2 in strengths]
    trials = [{**candidate, "validation_top_accuracy": int(hits[i]) / counts.total(),
               "hits": int(hits[i])} for i, candidate in enumerate(candidates)]
    # Ties favor the simpler method globally and the predeclared grid order.
    winner = max(range(n_scores), key=lambda i: (int(hits[i]), -i))
    models = {}
    for kind in ("weighted", "rrf", "learned"):
        best = max((i for i, c in enumerate(candidates) if c["kind"] == kind),
                   key=lambda i: (int(hits[i]), -i))
        models[kind] = (candidates[best] if kind != "learned"
                        else _fit(list(blocks.values()), strengths[best - len(fixed)]))
    return {"selected": candidates[winner]["kind"], "models": models, "validation_trials": trials,
            "fold_queries": {str(fold): count for fold, count in counts.items()}, "calibration_fold": calibration,
            "selection_metric": "grouped validation query top in any validation positive",
            "ranking_queries": counts.total(), "assignment": assignment}


def calibration_triples(positives, negatives, assignment, fold):
    # Both directions of each fact have the same assignment.
    def in_fold(triples):
        return tuple(q.triple for q in queries(triples, "valid") if q.direction == "head"
                     and assignment[query_key(q.model_input)] == fold)
    return in_fold(positives), in_fold(negatives)
