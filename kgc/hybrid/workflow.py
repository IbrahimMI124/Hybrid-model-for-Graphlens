"""Resumable artifact-backed fitting, locked evaluation, and deployment."""
from contextlib import contextmanager
from pathlib import Path
import fcntl
import json
from time import perf_counter

from ..classification import fit_backend_calibration, evaluate_backend_classification
from ..evaluation import queries
from ..experiments import assert_full_study_data
from ..io import digest, write_csv
from ..perturbations import audit_intervention
from ..research.intervention_training import atomic_json
from ..research.runner import save_rows
from . import selectors
from .evaluation import evaluate_ranking, summarize_experiments
from .fusion import Hybrid, check_model
from .sources import Inputs, load_graph
from .training import calibration_triples, fit_hybrid, query_key, validation_folds

LETTERS = "ABCDEF"
SCHEMA = 1

CODEX_REVISION = "3132e426c2a6b643b70bad679905a3a6270be440"


@contextmanager
def operation_lock(output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    with (output / ".hybrid-operation.lock").open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"Another hybrid operation is using {output}") from exc
        yield


def _check_official_provenance(dataset, config, splits):
    if config.get("mode", "benchmark") != "benchmark":
        return
    recorded = dataset.provenance.get("source", {})
    actual = dataset.provenance["sha256"]
    if recorded.get("commit") != CODEX_REVISION or any(
        actual[split] != recorded.get("sha256", {}).get(split) for split in splits
    ):
        raise ValueError("Benchmark mode requires the pinned official CoDEx split files")


def config_for(path):
    config = json.loads(Path(path).read_text())
    mode = config.get("mode", "benchmark")
    if mode not in ("benchmark", "development"):
        raise ValueError("Hybrid mode must be benchmark or development")
    limit = config.get("limit_facts")
    if mode == "benchmark" and (limit is not None or config.get("allow_incomplete")):
        raise ValueError("Benchmark mode requires full splits and certified symbolic inputs")
    if limit is not None and (not isinstance(limit, int) or limit < 1):
        raise ValueError("limit_facts must be positive")
    letters = config.get("experiments", LETTERS)
    if not letters or set(letters) - set(LETTERS) or len(set(letters)) != len(letters):
        raise ValueError("Choose distinct experiments from A–F")
    return config


def plan(config):
    policy = config["anyburl"].get("policy", "fresh")
    available = {
        "complex_metadata": Path(config["complex"]["directory"]) /
                            ("curve.json" if config["complex"].get("format", "curve") == "curve" else "training.json"),
        "complex_checkpoint": Path(config["complex"]["directory"]) /
                              ("best.pt" if config["complex"].get("format", "curve") == "curve" else "model.pt"),
        "anyburl_catalog": Path(config["anyburl"]["file"]),
    }
    for key in ("mining_record", "native_vocabulary"):
        if config["anyburl"].get(key):
            available[key] = Path(config["anyburl"][key])
    if config.get("intervention"):
        available["intervention_plan"] = Path(config["intervention"]["plan"])
    frozen = config.get("frozen_hybrid")
    if frozen:
        available["frozen_hybrid"] = Path(frozen["lock"])
    return {"status": "ready for validation fitting" if all(p.is_file() for p in available.values()) else "blocked",
            "experiment_letters": list(config.get("experiments", LETTERS)),
            "mode": config.get("mode", "benchmark"),
            "rules": {"policy": policy, "subset": config["anyburl"].get("subset", "all")},
            "intervention": config.get("intervention"),
            "fitting": "frozen source coefficients" if frozen else "grouped validation",
            "inputs": {name: {"path": str(path), "available": path.is_file()} for name, path in available.items()},
            "noise_performance": "unexecuted; preserve held-out collision audit"}


def _validation(dataset, config):
    valid = dataset.valid[:config.get("limit_facts")]
    neg = dataset.valid_negatives[:config.get("limit_facts")] if "E" in config.get("experiments", LETTERS) else ()
    if "E" in config.get("experiments", LETTERS) and not neg:
        raise ValueError("Experiment E needs the official verified validation negatives")
    return valid, neg


def _locked(path):
    record = json.loads(Path(path).read_text())
    if record["schema"] != SCHEMA or set(record["models"]) != {"weighted", "rrf", "learned"}:
        raise ValueError("Invalid hybrid lock schema")
    if record["selected"] not in record["models"] or set(record["selectors"]) != set(selectors.NAMES):
        raise ValueError("Invalid selected model or selector state")
    for kind, model in record["models"].items():
        if check_model(model)["kind"] != kind:
            raise ValueError("Hybrid model kind differs from its serialized slot")
    return record


def _fit_models(inputs, config, valid, neg):
    settings = config.get("training", {})
    if not config.get("frozen_hybrid"):
        return fit_hybrid(inputs, valid, neg, allow_incomplete=inputs.allow_incomplete, **settings)
    frozen = config["frozen_hybrid"]
    path = Path(frozen["lock"])
    if digest(path) != frozen["sha256"]:
        raise ValueError("Frozen hybrid checksum mismatch")
    source = _locked(path)
    if source["config"].get("frozen_hybrid"):
        raise ValueError("Frozen hybrid must point to the original fitted lock")
    if source["inputs"]["validation_sha256"] != inputs.provenance["validation_sha256"]:
        raise ValueError("Frozen hybrid uses a different validation split")
    if source["inputs"]["graph_sha256"] != inputs.provenance["original_graph_sha256"]:
        raise ValueError("Frozen hybrid must be fitted on the original graph")
    if config.get("mode", "benchmark") != source["config"].get("mode", "benchmark"):
        raise ValueError("Frozen hybrid and target must have the same evaluation mode")
    assignment = validation_folds(valid, neg, settings.get("folds", 4))
    fold = source["calibration_fold"] if neg else None
    if neg:
        cal = calibration_triples(valid, neg, assignment, fold)
        if not all(cal) or config.get("limit_facts") != source["config"].get("limit_facts"):
            raise ValueError("Frozen hybrid calibration requires matching validation folds")
        if source["fold_assignment"] != _fold_records(assignment):
            raise ValueError("Frozen hybrid calibration requires identical validation groups")
    return {"selected": source["selected"], "models": source["models"], "calibration_fold": fold,
            "assignment": assignment, "frozen_from_sha256": frozen["sha256"],
            "selection_metric": "source model parameters and preprocessing fixed"}


def _fold_records(assignment):
    return [[*key, fold] for key, fold in sorted(assignment.items())]


def _classification_backends(inputs, locked):
    return {"embedding": inputs.neural(), "rules": inputs.rules(inputs.rule_subset),
            "hybrid": Hybrid(inputs, locked["models"][locked["selected"]],
                             allow_incomplete=inputs.allow_incomplete)}


def fit(dataset, config, output):
    assert_full_study_data(dataset)
    _check_official_provenance(dataset, config, ("train", "valid", "valid_negatives"))
    active, intervention = load_graph(dataset, config)
    destination = Path(output) / "hybrid-lock.json"
    inputs = Inputs(active, config, output)
    try:
        if destination.exists():
            old = _locked(destination)
            _check_inputs(old, inputs, config)
            return old
        valid, neg = _validation(active, config)
        start = perf_counter()
        locked = _fit_models(inputs, config, valid, neg)
        assignment = locked.pop("assignment")
        cal_fold = locked["calibration_fold"]
        val_queries = [q for q in queries(valid, "valid") if assignment[query_key(q.model_input)] != cal_fold]
        profiles = selectors.profiles(inputs, (q.model_input for q in val_queries))
        selector_models = selectors.fit(profiles, val_queries)
        calibration = {}
        if neg:
            positive, negative = calibration_triples(valid, neg, assignment, cal_fold)
            for name, backend in _classification_backends(inputs, locked).items():
                calibration[name] = fit_backend_calibration(backend, positive, negative)
        record = {**locked, "schema": SCHEMA, "status": "validation locked", "config": config,
                  "inputs": inputs.provenance, "intervention": intervention,
                  "selectors": selector_models, "classification": calibration,
                  "fold_assignment": _fold_records(assignment),
                  "calibration_isolation": "components group both directions, repeated masked keys and validation negatives",
                  "fit_seconds": perf_counter() - start}
        atomic_json(destination, record)
        return record
    finally:
        inputs.close()


def _check_inputs(locked, inputs, config):
    if locked["config"] != config or locked["inputs"] != inputs.provenance:
        raise ValueError("Config or artifact provenance differs from the validation lock")


def evaluate(dataset, config, output):
    assert_full_study_data(dataset)
    _check_official_provenance(dataset, config, ("train", "valid", "valid_negatives", "test", "test_negatives"))
    active, intervention = load_graph(dataset, config)
    output = Path(output)
    path = output / "hybrid-lock.json"
    locked = _locked(path)
    audit_intervention(dataset, active.graph)
    inputs = Inputs(active, config, output)
    try:
        _check_inputs(locked, inputs, config)
        prefix = config.get("limit_facts")
        letters = config.get("experiments", LETTERS)
        state = output / "hybrid-results.json"
        if state.exists():
            saved = json.loads(state.read_text())
            if saved["lock_sha256"] != digest(path) or saved["splits"] != dataset.provenance["sha256"]:
                raise ValueError("Completed hybrid result provenance differs")
            for name, checksum in saved["artifacts"].items():
                if digest(output / name) != checksum:
                    raise ValueError(f"Completed output changed: {name}")
            return saved
        valid, _ = _validation(active, config)
        rows, cases, timing = evaluate_ranking(
            inputs, active, locked, active.test[:prefix], (q.model_input for q in queries(valid, "valid")))
        result = summarize_experiments(rows, inputs.features.diag.relation_stats, letters)
        if "C" in letters:
            result["experiments"]["C"]["skipped_composition_pairs"] = inputs.features.pattern_skips
        if "B" in letters:
            result["experiments"]["B"] = {"intervention": intervention, "symbolic_policy": inputs.rule_policy,
                                          "hybrid_policy": "frozen" if config.get("frozen_hybrid") else "condition validation fit",
                                          "embedding_policy": "checkpoint trained on active graph"}
        if "D" in letters:
            result["experiments"]["D"] = {"catalog_sha256": inputs.provenance["catalog_sha256"],
                                          "rule_subset": inputs.rule_subset,
                                          "constant_policy": "identical original constant-bearing lines across fixed-constant caps",
                                          "embedding_sha256": inputs.neural_hash}
        files = ["hybrid-queries.json.gz", "hybrid-cases.json"]
        if "E" in letters:
            classification = {}
            for name, backend in _classification_backends(inputs, locked).items():
                convention = ("absent native tail support abstains and contributes zero to raw discrimination"
                              if name == "rules" else "all triples scored in the shared vocabulary")
                classification[name], predictions = evaluate_backend_classification(
                    backend, active.test[:prefix], active.test_negatives[:prefix],
                    locked["classification"][name], convention)
                filename = f"hybrid-classification-{name}.csv"
                write_csv(output / filename, predictions)
                files.append(filename)
            result["experiments"]["E"] = {"classification": classification, "noise_status": "unexecuted",
                                          "noise_audit": "17 of 18 rejected; all untrained on CoDEx-S"}
        temporary = output / "hybrid-queries.tmp"
        save_rows(temporary, rows)
        temporary.replace(output / files[0])
        atomic_json(output / files[1], cases)
        info = {**result, "status": "complete", "mode": config.get("mode", "benchmark"),
                "selected": locked["selected"], "lock_sha256": digest(path),
                "splits": dataset.provenance["sha256"], "inputs": inputs.provenance,
                "symbolic_complete": all(r["symbolic_certified"] for r in rows),
                "timing": timing, "artifacts": {name: digest(output / name) for name in files},
                "interpretation": ("CoDEx-S has been examined repeatedly and is exploratory"
                                   if dataset.provenance.get("dataset") == "CoDEx-S"
                                   else "interpret within the declared dataset and model cohort")}
        atomic_json(state, info)
        return info
    finally:
        inputs.close()


def predict(dataset, config, output, query, limit):
    _check_official_provenance(dataset, config, ("train", "valid", "valid_negatives"))
    active, _ = load_graph(dataset, config)
    locked = _locked(Path(output) / "hybrid-lock.json")
    inputs = Inputs(active, config, output)
    try:
        _check_inputs(locked, inputs, config)
        result = Hybrid(inputs, locked["models"][locked["selected"]],
                        allow_incomplete=inputs.allow_incomplete).predict(query)
        blocked = inputs.features.train.answers.get(query, ())
        ordered = sorted(result.candidates, key=lambda p: (-p[1], p[0]))
        return {"query": list(query_key(query)), "method": locked["selected"],
                "symbolic_support_certified": result.metadata["symbolic_support_certified"],
                "predictions": [p for p in ordered if p[0] not in blocked][:limit]}
    finally:
        inputs.close()
