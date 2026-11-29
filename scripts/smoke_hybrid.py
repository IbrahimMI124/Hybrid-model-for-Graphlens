"""Run one local ComplEx epoch, two seconds of AnyBURL, and a 24-fact hybrid smoke."""
import argparse
import json
from pathlib import Path

from kgc.backends.anyburl import mine
from kgc.backends.embedding import EmbeddingBackend
from kgc.data import load_dataset
from kgc.evaluation import ModelQuery
from kgc.hybrid.workflow import config_for, evaluate, fit, operation_lock, predict
from kgc.io import digest, write_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", default="data/codex-s")
    parser.add_argument("--jar", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    graph = load_dataset(args.data)
    root = args.output.resolve()
    embedding = root / "embedding"
    mining = root / "mining"
    run = root / "run"
    with operation_lock(run):
        if not (embedding / "training.json").exists():
            EmbeddingBackend(graph.graph, {
                "model": "ComplEx", "embedding_dim": 16, "epochs": 1,
                "batch_size": 256, "learning_rate": .01, "num_negs_per_pos": 2,
                "threads": 1, "device": "cpu", "seed": 0,
            }).fit(embedding)
        record = mining / "training.json"
        if record.exists():
            saved = json.loads(record.read_text())
            if saved["jar_sha256"] != digest(args.jar):
                raise ValueError("Provide the same AnyBURL binary for a resumed smoke")
            rule_file = mining / Path(saved["rules_file"]).name
        else:
            rule_file, saved = mine(graph.graph, {
                "jar": str(args.jar.resolve()), "seconds": 2, "max_length": 3,
                "min_support": 2, "threads": 1, "heap": "512M",
            }, mining)
        config_path = root / "config.json"
        write_json(config_path, {"mode": "development", "limit_facts": 24, "experiments": "ABCDEF",
            "complex": {"directory": str(embedding), "format": "legacy", "sha256": digest(embedding / "model.pt")},
            "anyburl": {"file": str(rule_file), "sha256": saved["rule_file_sha256"],
                        "mined_graph_sha256": saved["training_graph_sha256"], "mining_record": str(record)}})
        config = config_for(config_path)
        locked = fit(graph, config, run)
        result = evaluate(graph, config, run)
        query = ModelQuery("Q142", "P27", "head")
        prediction = predict(graph, config, run, query, 3)
        print(json.dumps({"mode": result["mode"], "status": result["status"],
                          "catalog_rules": saved["rule_count"], "selected": locked["selected"],
                          "directional_test_queries": result["metrics"]["hybrid"]["n_queries"],
                          "symbolic_complete": result["symbolic_complete"], "prediction": prediction}, indent=2))


if __name__ == "__main__":
    main()
