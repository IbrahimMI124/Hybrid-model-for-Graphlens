"""Collect completed A–F cells and compare predeclared B/D arms."""
from collections import defaultdict
from itertools import product
from pathlib import Path
import json

import numpy as np

from ..io import digest, write_csv, write_json
from ..reporting import markdown_table
from ..research.runner import load_rows

MODELS = ("embedding", "rules", "hybrid", "controls", "controls + rule evidence")
IDENTITY = ("query_id", "triple_id", "head", "relation", "tail", "direction")


def _verified(folder):
    location = Path(folder)
    path = location / "hybrid-results.json"
    if not path.is_file():
        return None, None
    result = json.loads(path.read_text())
    lock = location / "hybrid-lock.json"
    if result["lock_sha256"] != digest(lock):
        raise ValueError(f"Evaluation lock changed in {location}")
    for artifact, expected in result["artifacts"].items():
        if digest(location / artifact) != expected:
            raise ValueError(f"Completed hybrid output changed: {location / artifact}")
    return result, json.loads(lock.read_text())


def _grid(names, completed):
    grid = {}
    for name in names:
        result, lock, cell = completed[name]
        factors = (cell.get("draw", 0), result["inputs"]["neural_seed"], cell.get("miner", 0))
        if factors in grid:
            raise ValueError("Duplicate draw/neural seed/miner cell")
        grid[factors] = (result, lock, cell)
    axes = tuple(sorted({key[i] for key in grid}) for i in range(3))
    if set(grid) != set(product(*axes)):
        raise ValueError("Missing draw, neural seed, or miner realization in a contrast")
    return grid, axes


def _contrast(spec, completed, repetitions=1000):
    treatment, tx = _grid(spec["treatment"], completed)
    control, cx = _grid(spec["control"], completed)
    letter = spec["experiment"]
    independent_miners = spec.get("mining", "fixed") == "independent"
    if letter not in "BD" or spec.get("mining", "fixed") not in ("fixed", "independent"):
        raise ValueError("Use a B or D contrast with fixed or independent mining")
    if tx[:2] != cx[:2] or (not independent_miners and tx[2] != cx[2]):
        raise ValueError("Draws and neural seeds must match across contrast arms")
    records = [value for arm in (treatment, control) for value in arm.values()]
    if any(letter not in value["experiments"] for value, _, _ in records):
        raise ValueError("An arm lacks the declared experiment")
    if len({value["mode"] for value, _, _ in records}) != 1:
        raise ValueError("Development and benchmark cohorts cannot be mixed")
    if any(value["splits"] != records[0][0]["splits"] for value, _, _ in records):
        raise ValueError("Contrast arms must use identical official splits")
    for draw in tx[0]:
        for arm, axes in ((treatment, tx), (control, cx)):
            hashes = {arm[draw, axes[1][0], miner][0]["inputs"]["catalog_sha256"] for miner in axes[2]}
            if len(hashes) != len(axes[2]):
                raise ValueError("An independent miner axis repeats a catalog")
            if any(arm[draw, seed, miner][0]["inputs"]["catalog_sha256"] !=
                   arm[draw, axes[1][0], miner][0]["inputs"]["catalog_sha256"]
                   for seed, miner in product(*axes[1:])):
                raise ValueError("The same miner cell must share a catalog across neural seeds")
        for seed, miner in product(*tx[1:]):
            if independent_miners:
                continue
            t, _, _ = treatment[draw, seed, miner]
            c, _, _ = control[draw, seed, miner]
            if t["inputs"]["catalog_sha256"] != c["inputs"]["catalog_sha256"]:
                raise ValueError("Fixed-rule contrasts must share the same source catalog")
            if letter == "D":
                tl = treatment[draw, seed, miner][1]
                cl = control[draw, seed, miner][1]
                if (t["inputs"]["checkpoint_sha256"] != c["inputs"]["checkpoint_sha256"] or
                        tl["models"] != cl["models"] or tl["selected"] != cl["selected"] or
                        t["inputs"]["graph_sha256"] != c["inputs"]["graph_sha256"]):
                    raise ValueError("D requires identical graph, neural checkpoint and hybrid parameters")
    if letter == "D" and independent_miners:
        raise ValueError("D changes subsets within each fixed catalog")

    reference, counts = None, None
    arrays = []
    for arm, axes in ((treatment, tx), (control, cx)):
        vectors = []
        for key in product(*axes):
            record, _, cell = arm[key]
            if not record["symbolic_complete"]:
                raise ValueError("B/D primary contrast requires certified symbolic rankings")
            rows = load_rows(Path(cell["output"]) / "hybrid-queries.json.gz")
            identity = [tuple(row[field] for field in IDENTITY) for row in rows]
            if reference is None:
                reference = identity
                groups = defaultdict(list)
                for index, row in enumerate(rows):
                    groups[row["triple_id"]].append(index)
                counts = np.array([len(index) for index in groups.values()])
            elif identity != reference:
                raise ValueError("B/D cohorts evaluated different query identities")
            clean = np.array([[row["models"][name]["hits1"] for name in MODELS] for row in rows])
            vectors.append(np.stack([clean[index].sum(axis=0) for index in groups.values()]))
        arrays.append(np.stack(vectors).reshape(*(len(axis) for axis in axes), len(counts), len(MODELS)))
    a, b = arrays
    point = a.mean(axis=(1, 2)).sum(axis=1) / counts.sum() - b.mean(axis=(1, 2)).sum(axis=1) / counts.sum()
    rng = np.random.default_rng(4137)
    n_draw, n_seed, n_a, n_b = len(tx[0]), len(tx[1]), len(tx[2]), len(cx[2])
    estimates = np.empty((repetitions, n_draw, len(MODELS)))
    pooled = np.empty((repetitions, len(MODELS)))
    for i in range(repetitions):
        facts = rng.integers(len(counts), size=len(counts))
        seeds = rng.integers(n_seed, size=n_seed)
        draw_order = rng.integers(n_draw, size=n_draw)
        for draw in range(n_draw):
            t_idx = rng.integers(n_a, size=n_a)
            c_idx = rng.integers(n_b, size=n_b) if independent_miners else t_idx
            ar, br = (x[draw][np.ix_(seeds, miners, facts)].mean(axis=(0, 1)).sum(axis=0)
                      for x, miners in ((a, t_idx), (b, c_idx)))
            estimates[i, draw] = (ar - br) / counts[facts].sum()
        pooled[i] = estimates[i, draw_order].mean(axis=0)
    labels = MODELS
    if letter == "B":
        labels += ("hybrid minus embedding", "hybrid minus rules")
        def add_model_gaps(array):
            return np.concatenate((array, array[..., 2:3] - array[..., :2]), axis=-1)
        point, estimates, pooled = map(add_model_gaps, (point, estimates, pooled))
    output = []
    for scope, values, intervals in zip((*tx[0], "average"), np.r_[point, point.mean(axis=0)[None, :]],
                                        (*estimates.transpose(1, 0, 2), pooled)):
        limits = np.quantile(intervals, (.025, .975), axis=0)
        for i, name in enumerate(labels):
            output.append({"experiment": letter, "contrast": spec["name"], "draw": scope, "model": name,
                           "difference": float(values[i]), "ci_low": float(limits[0, i]), "ci_high": float(limits[1, i]),
                           "n_facts": len(counts), "n_queries": int(counts.sum()), "neural_seeds": n_seed,
                           "treatment_miners": n_a, "control_miners": n_b,
                           "bootstrap": "shared facts and paired neural seeds, with declared miner and draw resampling"})
    return output


def report(manifest, output):
    declaration = json.loads(Path(manifest).read_text())
    from .workflow import config_for, plan

    completed, cells, metrics = {}, [], []
    classification, paired, scenarios, complementarity = [], [], [], []
    for cell in declaration["cells"]:
        if cell["name"] in {row["cell"] for row in cells}:
            raise ValueError(f"Duplicate cell name {cell['name']}")
        result, lock = _verified(cell["output"])
        prereqs = plan(config_for(cell["config"])) if not result and cell.get("config") else None
        status = result["status"] if result else "blocked" if prereqs and prereqs["status"] == "blocked" else "pending"
        cells.append({"cell": cell["name"], "status": status,
                      "mode": result["mode"] if result else prereqs["mode"] if prereqs else None,
                      "output": cell["output"]})
        if result:
            completed[cell["name"]] = (result, lock, cell)
            metrics.extend({"cell": cell["name"], "mode": result["mode"], "model": model, **values}
                           for model, values in result["metrics"].items())
            paired.extend({"cell": cell["name"], **row} for row in result["paired_comparisons"])
            exps = result["experiments"]
            for letter, rows in (("A", exps.get("A", [])), ("C", exps.get("C", {}).get("strata", []))):
                for row in rows:
                    for comparison in row["comparisons"]:
                        scenarios.append({"cell": cell["name"], "experiment": letter, **row,
                                          **comparison, "comparisons": None})
            classification.extend({"cell": cell["name"], "model": name, **row}
                                  for name, row in exps.get("E", {}).get("classification", {}).items())
            complementarity.extend({"cell": cell["name"], "endpoint": metric, **row}
                                   for metric, row in exps.get("F", {}).items())
    contrasts, pending = [], []
    declared = {row["cell"] for row in cells}
    for contrast in declaration.get("contrasts", []):
        if not contrast["treatment"] or not contrast["control"]:
            raise ValueError("Contrasts require both treatment and control cells")
        required = set(contrast["treatment"] + contrast["control"])
        if required - declared:
            raise ValueError("Contrasts reference undeclared cells")
        missing = sorted(required - completed.keys())
        if missing:
            pending.append({"contrast": contrast["name"], "missing": missing})
        else:
            contrasts.extend(_contrast(contrast, completed))
    output = Path(output)
    write_csv(output / "cells.csv", cells)
    write_csv(output / "ranking.csv", metrics)
    write_csv(output / "contrasts.csv", contrasts)
    write_csv(output / "paired-ranking.csv", paired)
    write_csv(output / "scenarios.csv", scenarios)
    write_csv(output / "classification.csv", classification)
    write_csv(output / "complementarity.csv", complementarity)
    write_json(output / "pending-contrasts.json", pending)
    summary = "# GraphLens hybrid results\n\nCoDEx-S outcomes are exploratory. Development runs are labeled separately.\n\n"
    summary += markdown_table(cells, ["cell", "status", "mode", "output"]) + "\n\n"
    summary += markdown_table(metrics, ["cell", "mode", "model", "n_queries", "hits1", "hits3", "hits10",
                                        "mrr_exact", "coverage", "candidate_generation_recall",
                                        "train_only_top_accuracy"]) + "\n\n"
    if contrasts:
        summary += markdown_table(contrasts, ["experiment", "contrast", "draw", "model",
                                              "difference", "ci_low", "ci_high"]) + "\n\n"
    if classification:
        summary += "## Verified hard negatives\n\n" + markdown_table(
            classification, ["cell", "model", "auroc_raw", "average_precision_raw", "brier_calibrated_all",
                             "balanced_accuracy_on_covered", "n_abstained"]) + "\n\n"
    if pending:
        summary += "Pending contrasts are recorded in pending-contrasts.json.\n\n"
    summary += "Noise performance remains unexecuted. See each cell’s hybrid-results.json for A–F details.\n"
    (output / "report.md").write_text(summary)
    return {"cells": len(cells), "complete": len(completed), "pending_contrasts": len(pending)}
