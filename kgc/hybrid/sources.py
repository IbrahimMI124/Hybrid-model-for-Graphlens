"""Verify saved base models and cache only unfiltered masked predictions."""
from dataclasses import asdict
from functools import lru_cache
from pathlib import Path
import json
import sqlite3
import zlib

from ..evaluation import ModelQuery, Prediction, queries
from ..io import digest, environment, triple_digest
from ..research.families import AuditedRules, describe
from ..research.evidence_inference import native_rule_info
from ..research.structure import native_vocabulary
from ..research.intervention_training import atomic_json
from .features import FeatureBuilder

CANDIDATE_SCHEMA = 3
SUBSETS = ("all", "general", "constants", "constants_general",
           *(f"{prefix}_le{n}" for prefix in ("general", "fixed_constants_general") for n in (1, 2, 3)))


class CandidateRules(AuditedRules):
    def __init__(self, graph, path, indices, attribution=True):
        super().__init__(graph, path, certify_support=True, token_indices=indices,
                         retain_catalog_metadata=False, qa_options={"collect_rules": attribution})
        self.attribution = attribution
        self.info = native_rule_info(self) if attribution else None

    def predict(self, query):
        prediction = super().predict(query)
        if not self.attribution or not prediction.candidates:
            return prediction
        attributions = self.qa.get_rules(as_string=False)
        if len(attributions) != 1 or len(attributions[0]) != len(prediction.candidates):
            raise ValueError("Native candidate/rule attribution alignment mismatch")
        leaders, evidence, structures = {}, {}, {}
        for (entity, score), rule_ids in zip(prediction.candidates, attributions[0]):
            if not rule_ids or abs(self.info(rule_ids[0])["score"] - score) > 1e-10:
                raise ValueError("Leading rule score disagrees with the native scalar")
            leaders[entity] = rule_ids[0]
            summaries, structure_scores = {}, {}
            for i in dict.fromkeys(rule_ids):
                info = self.info(i)
                native = info["family"]
                family = "general" if native == "B" else "prior" if native == "Z" else "constant"
                if family not in summaries:
                    summaries[family] = {"count": 0, "confidence": info["raw"],
                                         "support": info["support"], "length": info["length"],
                                         "any_strong": False}
                summaries[family]["count"] += 1
                if info["raw"] >= .5 and info["support"] >= 5:
                    summaries[family]["any_strong"] = True
                structure = info["structure"]
                if structure:
                    structure_scores[structure] = max(structure_scores.get(structure, 0.), info["score"])
            evidence[entity] = summaries
            if structure_scores:
                structures[entity] = structure_scores
        prediction.evidence = evidence
        prediction.metadata.update({"leader_ids": leaders, "structures": structures})
        return prediction

    def check_limit(self, masked_queries):
        from c_clause import QAHandler
        from clause import Options

        options = Options()
        for key, value in self.effective_qa_options.items():
            options.set("qa_handler." + key, value)
        options.set("qa_handler.topk", 2 * len(self.graph.entities) + 1)
        options.set("qa_handler.collect_rules", False)
        wider = QAHandler(options=options.get("qa_handler"))
        for q in masked_queries:
            prediction = super().predict(q)
            if not prediction.metadata.get("query_representable", True):
                continue
            wider.calculate_answers(queries=[(q.known, q.relation)], loader=self.loader, direction=q.direction)
            if prediction.candidates != [(str(e), float(s)) for e, s in wider.get_answers(as_string=True)[0]]:
                self.certify_support = False
                break
        return self.certify_support


class Cache:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode = WAL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS predictions (
            source TEXT, known TEXT, relation TEXT, direction TEXT, payload BLOB,
            PRIMARY KEY (source, known, relation, direction))""")

    def prediction(self, source, query, backend):
        if not isinstance(query, ModelQuery):
            raise TypeError("Prediction cache accepts masked queries only")
        key = (source, query.known, query.relation, query.direction)
        row = self.db.execute("""SELECT payload FROM predictions WHERE
            source=? AND known=? AND relation=? AND direction=?""", key).fetchone()
        if row is not None:
            record = json.loads(zlib.decompress(row[0]))
            record["candidates"] = [tuple(pair) for pair in record["candidates"]]
            return Prediction(**record)
        prediction = backend().predict(query)
        record = zlib.compress(json.dumps(asdict(prediction), separators=(",", ":")).encode(), level=1)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO predictions VALUES (?, ?, ?, ?, ?)", (*key, record))
        return prediction

    def close(self):
        self.db.close()


def load_graph(dataset, config):
    intervention = config.get("intervention")
    if intervention is None:
        return dataset, None
    # Only checked-in removal protocols are interpreted here. The ordinary
    # split audit is reserved for the evaluation stage and all noise remains gated.
    declaration = json.loads(Path(intervention["plan"]).read_text())
    masks = declaration.get("interventions", declaration.get("graph_design", {}))
    name = intervention["condition"]
    record = masks[name]
    removed = set(record["removed_indices"])
    if len(removed) != len(record["removed_indices"]) or not removed <= set(range(len(dataset.graph.triples))):
        raise ValueError("Invalid removal mask")
    graph = dataset.graph.with_triples(tuple(t for i, t in enumerate(dataset.graph.triples) if i not in removed))
    if triple_digest(graph.triples) != record["training_graph_sha256"]:
        raise ValueError("Removal mask did not reproduce its declared graph")
    return dataset.with_graph(graph), {"condition": name, **record}


def _checked_digest(path, expected, description):
    value = digest(path)
    if value != expected:
        raise ValueError(f"{description} checksum mismatch: {path}")
    return value


def _subset(source, role, output):
    if role == "all":
        return source
    source_hash = digest(source)
    folder = output / "rule-subsets" / source_hash
    folder.mkdir(parents=True, exist_ok=True)
    destination = folder / f"{role}.rules"
    manifest = destination.with_suffix(".json")
    if manifest.exists():
        _checked_digest(destination, json.loads(manifest.read_text())["sha256"], "Rule subset")
        return destination
    temporary = destination.with_suffix(".tmp")
    with source.open() as src, temporary.open("w") as dst:
        for line in src:
            if not line.strip():
                continue
            rule = describe(line)
            general = rule["general_relational"]
            constant = rule["constant_bearing"] and not rule["unconditional_prior"]
            if role.startswith(("general_le", "fixed_constants_general_le")):
                general = general and rule["length"] <= int(role[-1])
            if (general and role != "constants") or (constant and not role.startswith("general")):
                dst.write(line if line.endswith("\n") else line + "\n")
    temporary.replace(destination)
    atomic_json(manifest, {"sha256": digest(destination), "source_sha256": source_hash, "subset": role})
    return destination


class Inputs:
    """Lazy base artifacts, verified by graph, vocabularies and content hashes."""
    def __init__(self, dataset, config, output, diagnostics=None):
        self.graph = dataset.graph
        self.validation_probes = tuple(q.model_input for q in queries(dataset.valid[:4], "valid"))
        self.output = Path(output)
        self.output.mkdir(parents=True, exist_ok=True)
        self.config = config
        self.allow_incomplete = bool(config.get("allow_incomplete", False))
        self.features = FeatureBuilder(self.graph, config.get("composition_budget", 2_000_000), diagnostics)
        self.cache = Cache(self.output / "candidates.sqlite3")
        self._model = None
        self._rule_backends = {}
        neural = config["complex"]
        self.neural_folder = Path(neural["directory"])
        self.neural_format = neural.get("format", "curve")
        filenames = {"curve": ("best.pt", "curve.json"), "legacy": ("model.pt", "training.json")}
        model_file, metadata_file = filenames[self.neural_format]
        metadata = self.neural_folder / metadata_file
        curve = json.loads(metadata.read_text())
        self.graph_hash = triple_digest(self.graph.triples)
        if (curve["training_graph_sha256"] != self.graph_hash or
                curve.get("status", "complete") != "complete" or curve["config"]["model"] != "ComplEx"):
            raise ValueError("Expected a completed ComplEx checkpoint on the active graph")
        self.neural_hash = _checked_digest(self.neural_folder / model_file, neural["sha256"], "ComplEx")

        source = config["anyburl"]
        self.rules_path = Path(source["file"])
        rule_hash = _checked_digest(self.rules_path, source["sha256"], "AnyBURL")
        base = dataset.filter_training_positives
        if base is None:
            base = dataset.graph.triples
        self.rule_policy = source.get("policy", "fresh")
        if self.rule_policy not in ("fresh", "frozen"):
            raise ValueError("Rule policy must be fresh or frozen")
        expected_graph = self.graph_hash if self.rule_policy == "fresh" else triple_digest(base)
        if source["mined_graph_sha256"] != expected_graph:
            raise ValueError("The catalog mining graph differs from its declared policy")
        if source.get("mining_record"):
            mining = json.loads(Path(source["mining_record"]).read_text())
            if mining["training_graph_sha256"] != expected_graph or mining["rule_file_sha256"] != rule_hash:
                raise ValueError("Rule catalog and mining record differ")
        self.rule_subset = source.get("subset", "all")
        if self.rule_subset not in SUBSETS:
            raise ValueError("Unknown symbolic rule subset")
        original = self.graph.with_triples(base)
        if source.get("native_vocabulary"):
            registry = json.loads(Path(source["native_vocabulary"]).read_text())
            if registry["source_training_graph_sha256"] != triple_digest(base):
                raise ValueError("Native vocabulary graph mismatch")
            self.indices = registry
        else:
            self.indices = native_vocabulary(original)
        if (set(self.indices["entities"]) != set(self.graph.entities) or
                set(self.indices["relations"]) != set(self.graph.relations)):
            raise ValueError("Native vocabulary differs from the declared entity or relation universe")
        bits = {"graph_sha256": self.graph_hash,
                "original_graph_sha256": triple_digest(base),
                "version": CANDIDATE_SCHEMA, "native_indices": self.indices,
                "candidate_ids": self.graph.entities, "relation_ids": self.graph.relations,
                "backend_versions": environment()["versions"]}
        self.neural_key = json.dumps({**bits, "checkpoint": self.neural_hash, "metadata": digest(metadata)}, sort_keys=True)
        self.rule_key = json.dumps({**bits, "catalog": rule_hash}, sort_keys=True)
        self.provenance = {"graph_sha256": self.graph_hash, "original_graph_sha256": triple_digest(base),
                           "checkpoint_sha256": self.neural_hash, "neural_seed": curve["config"]["seed"],
                           "checkpoint_format": self.neural_format, "checkpoint_metadata_sha256": digest(metadata),
                           "catalog_sha256": rule_hash, "rule_policy": self.rule_policy, "rule_subset": self.rule_subset,
                           "mining_graph_sha256": source["mined_graph_sha256"],
                           "native_indices": self.indices, "backend_versions": bits["backend_versions"],
                           "validation_sha256": dataset.provenance["sha256"]["valid"],
                           "calibration_sha256": dataset.provenance["sha256"]["valid_negatives"],
                           "composition_budget": config.get("composition_budget", 2_000_000),
                           "allow_incomplete": self.allow_incomplete, "candidate_schema": CANDIDATE_SCHEMA}
        from hashlib import sha256
        self.neural_key = sha256(self.neural_key.encode()).hexdigest()
        self.rule_key = sha256(self.rule_key.encode()).hexdigest()

    def neural(self):
        if self._model is None:
            if self.neural_format == "curve":
                from ..research.curves import load_curve
                self._model, _ = load_curve(self.graph, self.neural_folder)
            else:
                from ..backends.embedding import EmbeddingBackend
                self._model = EmbeddingBackend.load(self.graph, self.neural_folder)
        return self._model

    def rules(self, role):
        if role not in self._rule_backends:
            backend = CandidateRules(self.graph, _subset(self.rules_path, role, self.output), self.indices)
            if not backend.check_limit(self.validation_probes) and not self.allow_incomplete:
                raise ValueError(f"Native support is uncertified for {role}. Only exploratory runs can allow this.")
            # The full catalog can dominate memory. Retain only the current loader
            # and answer-free cache entries when switching symbolic families.
            self._rule_backends.clear()
            self._rule_backends[role] = backend
        return self._rule_backends[role]

    def symbolic(self, query, role=None):
        role = self.rule_subset if role is None else role
        return self.cache.prediction(f"{self.rule_key}:{role}", query, lambda: self.rules(role))

    def predict(self, query):
        neural = self.cache.prediction(self.neural_key, query, self.neural)
        return neural, self.symbolic(query)

    def close(self):
        self.cache.close()
