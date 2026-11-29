"""Evaluate locked predictions using the GraphLens filter and paired fact bootstrap."""
from collections import Counter, defaultdict
from itertools import product
from time import perf_counter

import numpy as np

from ..evaluation import FilterIndex, queries, rank_prediction, summarize
from ..statistics import paired_bootstrap
from ..research.evidence_inference import groundings
from .fusion import Hybrid
from .selectors import NAMES, choose, profiles, top


def _results(query, predictions, filters, blocked, entities, certified):
    records = {}
    for name, prediction in predictions.items():
        row = rank_prediction(query, prediction, entities, filters)
        # An exploratory fusion of truncated symbolic inputs has an order, but
        # it must stay out of the primary exact metric comparisons.
        if not certified and name not in ("embedding", "rules", *NAMES):
            row.update(ranking_exact=False, hits_certified=False, reciprocal_rank=None)
        answer = top(prediction, blocked)
        records[name] = {**row, "train_only_top": answer, "train_only_hit": int(answer == query.answer)}
    return records


def _case(inputs, query, predictions, locked, native, batch, outcome):
    graph = inputs.graph
    selected = locked["models"][locked["selected"]]
    names = ["embedding", "rules", "hybrid"]
    blocked = inputs.features.train.answers.get(query.model_input, ())
    candidates = list(dict.fromkeys(
        e for e in (query.answer, *(top(predictions[name], blocked) for name in names)) if e is not None))
    score_maps = {name: dict(predictions[name].candidates) for name in names}
    matrix = inputs.features.matrix(query.model_input, batch)
    leaders = native.metadata.get("leader_ids", {})
    result = []
    for entity in candidates:
        i = graph.entity_to_id[entity]
        item = {"entity": entity, "scores": {name: score_maps[name].get(entity) for name in names},
                "neural_rank": batch.neural_rank[i], "native_rule_rank": int(batch.rule_rank[i]) or None,
                "rule_evidence": native.evidence.get(entity, {})}
        if entity in leaders:
            item["native_rule_id"] = leaders[entity]
            item["leading_rule"] = inputs.rules(inputs.rule_subset).info(leaders[entity])
        if selected["kind"] == "learned":
            weights = np.asarray(selected["weights"]) / selected["scale"]
            values = matrix[i] * weights
            item["linear_contributions"] = dict(zip(selected["features"], values.tolist()))
        result.append(item)
    return {"query_id": query.query_id, "known": query.model_input.known,
            "relation": query.model_input.relation, "direction": query.direction, "target": query.answer,
            "outcome": outcome, "train_only_tops": {name: top(predictions[name], blocked) for name in names},
            "candidates": result}


def evaluate_ranking(inputs, dataset, locked, triples, validation_queries):
    qs = list(queries(triples, "test"))
    start = perf_counter()
    profile_map = profiles(inputs, (q.model_input for q in qs))
    profile_seconds = perf_counter() - start
    filters = FilterIndex(dataset.positives_for_filter("test"))
    train = inputs.features.train.answers
    fitted = {kind: Hybrid(inputs, model, allow_incomplete=inputs.allow_incomplete)
              for kind, model in locked["models"].items()}
    timings = Counter()
    rows, cases = [], {}
    seen = set(validation_queries)
    for query in qs:
        key = query.model_input
        start = perf_counter()
        neural, native = inputs.predict(key)
        batch = inputs.features.align(neural, native)
        timings["base_prediction_and_alignment"] += perf_counter() - start
        pred = {"embedding": neural, "rules": native}
        for kind, model in fitted.items():
            start = perf_counter()
            pred[kind] = model.prediction(key, neural, native, batch)
            timings[kind] += perf_counter() - start
        pred["hybrid"] = pred[locked["selected"]]
        for name in NAMES:
            backend = choose(name, locked["selectors"][name], profile_map[key])
            pred[name] = pred[backend]
        blocked = train.get(key, ())
        results = _results(query, pred, filters, blocked, dataset.graph.entities, native.exhaustive_support)
        successes = tuple(results[name]["hits1"] for name in ("embedding", "rules", "hybrid"))
        category = "".join(str(x) for x in successes)
        if category not in cases:
            cases[category] = _case(inputs, query, pred, locked, native, batch, category)
        target_rules = native.evidence.get(query.answer, {})
        is_covered = bool(native.candidates)
        strong = any(r["any_strong"]
                     for candidate in native.evidence.values() for r in candidate.values())
        n_general = any("general" in x for x in native.evidence.values())
        n_constants = any("constant" in x for x in native.evidence.values())
        diag = inputs.features.diag
        rows.append({"query_id": query.query_id, "triple_id": query.triple_id,
                     "head": query.triple[0], "relation": key.relation, "tail": query.triple[2],
                     "direction": key.direction, "unseen_masked_input": key not in seen,
                     "known_degree_group": diag.degree_group(key.known),
                     "symbolic_covered": is_covered, "symbolic_certified": native.exhaustive_support,
                     "symbolic_strength": ("strong" if strong else "weak") if is_covered else "no candidates",
                     "symbolic_families": ("both" if n_general and n_constants else
                                           "general" if n_general else "constants" if n_constants else "neither"),
                     "target_rule_families": sorted(target_rules),
                     "rule_truth_diagnostic": ("strong_rule_supports_truth" if any(x["any_strong"] for x in target_rules.values())
                                               else "rule_generates_truth" if target_rules
                                               else "rules_omit_truth" if native.exhaustive_support
                                               else "truth_not_returned_support_unknown"),
                     "success_pattern": category, "models": results})
    requests = {}
    for case in cases.values():
        for item in case["candidates"]:
            if item.get("leading_rule", {}).get("length"):
                key = (case["known"], case["relation"], item["entity"]) if case["direction"] == "tail" else (
                    item["entity"], case["relation"], case["known"])
                requests.setdefault(key, []).append(item)
    start = perf_counter()
    if requests:
        checked = groundings(inputs.rules(inputs.rule_subset), requests)
        for triple, items in requests.items():
            for item in items:
                witnesses = checked.get(triple, {}).get(item["native_rule_id"], [])
                item["training_witness"] = witnesses[0] if witnesses else None
    timings["case_witness_seconds"] = perf_counter() - start
    timing = {"masked_profile_seconds": profile_seconds, **timings,
              "scope": "profile generation may warm the masked caches; paired timing includes cache and feature cost"}
    return rows, list(cases.values()), timing


def paired(rows, left, right, metric, repetitions=1000):
    fields = ("query_id", "triple_id", "head", "tail", "relation", "direction")
    clean = [{**{k: row[k] for k in fields}, "embedding_value": row["models"][left][metric],
              "rule_value": row["models"][right][metric]} for row in rows]
    result = paired_bootstrap(clean, metric="value", repetitions=repetitions)
    return {**result, "estimand": f"{left} minus {right} {metric}",
            "left": left, "right": right, "metric": metric}


def _strata(rows, columns):
    summaries = []
    for column in columns:
        table = defaultdict(list)
        for row in rows:
            table[str(row[column])].append(row)
        for name, members in sorted(table.items()):
            summaries.append({"stratum": column, "value": name,
                              "n_facts": len({row["triple_id"] for row in members}),
                              "n_queries": len(members),
                              "hybrid_hits1": float(np.mean([r["models"]["hybrid"]["hits1"] for r in members])),
                              "comparisons": [paired(members, "hybrid", method, "hits1", 250)
                                              for method in ("embedding", "rules")]})
    return summaries


def summarize_experiments(rows, graph_stats, letters):
    metrics = {}
    for name in rows[0]["models"]:
        series = [r["models"][name] for r in rows]
        metrics[name] = {**summarize(series),
                         "train_only_top_accuracy": float(np.mean([r["train_only_hit"] for r in series]))}
    subset = [r for r in rows if r["unseen_masked_input"]]
    comparisons = [dict(scope=scope, **paired(selected, "hybrid", model, metric))
                   for scope, selected in (("all", rows), ("unseen masked inputs", subset)) if selected
                   for model in rows[0]["models"] if model != "hybrid"
                   for metric in ("hits1", "hits3", "hits10", "train_only_hit", "reciprocal_rank")
                   if all(r["models"]["hybrid"][metric] is not None and
                          r["models"][model][metric] is not None for r in selected)]
    reports = {}
    if "A" in letters:
        for row in rows:
            row["anyburl_generated_target"] = row["models"]["rules"]["true_returned"]
        reports["A"] = _strata(rows, ("symbolic_covered", "symbolic_strength", "symbolic_families",
                                       "anyburl_generated_target", "target_rule_families", "rule_truth_diagnostic"))
    if "C" in letters:
        frequencies = np.quantile([r["relation_frequency"] for r in graph_stats.values()], [1/3, 2/3])
        patterns = ("symmetry_strength", "best_inverse_strength",
                    "best_subsumption_strength", "best_composition_strength")
        for row in rows:
            stats = graph_stats[row["relation"]]
            for name in patterns:
                strength = stats.get(name)
                row[name] = ("unavailable" if strength is None else "zero" if strength == 0
                             else "below 0.5" if strength < .5 else "at least 0.5")
            group = ("low" if stats["relation_frequency"] <= frequencies[0] else
                     "medium" if stats["relation_frequency"] <= frequencies[1] else "high")
            row.update({"cardinality": stats["cardinality"], "relation_frequency_group": group,
                        "frequency_degree_stratum": f"{group}/{row['known_degree_group']}"})
        reports["C"] = {"relation_statistics": graph_stats,
                        "strata": _strata(rows, ("relation", "cardinality", "known_degree_group",
                                               "relation_frequency_group", "frequency_degree_stratum", *patterns)),
                        "scope": "descriptive training-graph patterns and paired outcome associations"}
    if "F" in letters:
        endpoints = {}
        for metric in ("hits1", "train_only_hit"):
            counts = Counter("".join(str(row["models"][name][metric]) for name in ("embedding", "rules", "hybrid"))
                             for row in rows)
            endpoints[metric] = {
                "order": ["embedding", "rules", "hybrid"],
                "counts": {a + b + c: counts[a + b + c] for a, b, c in product("01", repeat=3)},
                "recovered_both_missed": counts["001"],
                "overrode_correct_standalone": sum(counts[c] for c in ("010", "100", "110")),
                "gain_minus_loss_vs_complex": sum(counts[c] for c in ("001", "011")) - sum(counts[c] for c in ("100", "110")),
                "gain_minus_loss_vs_anyburl": sum(counts[c] for c in ("001", "101")) - sum(counts[c] for c in ("010", "110")),
                "standalone_oracle_union": sum(n for code, n in counts.items() if "1" in code[:2]) / len(rows),
                "scope": "oracle diagnostic only"}
        reports["F"] = endpoints
    return {"metrics": metrics, "paired_comparisons": comparisons, "experiments": reports,
            "n_unseen_masked_rows": len(subset)}
