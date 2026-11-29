from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

import numpy as np

from kgc.data import Dataset, TrainGraph
from kgc.evaluation import FilterIndex, ModelQuery, Prediction, queries, rank_prediction
from kgc.hybrid.features import FEATURES, FeatureBuilder, minmax
from kgc.hybrid.fusion import Hybrid, scores
from kgc.hybrid.reporting import report
from kgc.hybrid.sources import Cache
from kgc.hybrid.training import calibration_triples, fit_hybrid, query_key, validation_folds
from kgc.hybrid import workflow
from kgc.io import digest, write_json


def prediction(values, *, symbolic=False, certified=True):
    return Prediction(list(values), full_ranking=not symbolic, order_is_ranking=symbolic,
                      exhaustive_support=symbolic and certified)


class DemoInputs:
    def __init__(self, graph):
        self.graph = graph
        self.features = FeatureBuilder(graph)

    def predict(self, query):
        if not isinstance(query, ModelQuery):
            raise AssertionError("A gold-bearing query reached inference")
        neural = [(e, float(-abs(i - int(query.known)))) for i, e in enumerate(self.graph.entities)]
        rules = sorted([(e, float(1. / (1 + abs(i - int(query.known) - 1))))
                        for i, e in enumerate(self.graph.entities) if i != int(query.known)],
                       key=lambda pair: (-pair[1], pair[0]))
        return prediction(neural), prediction(rules, symbolic=True)


class WorkflowInputs(DemoInputs):
    def __init__(self, dataset, config, output):
        super().__init__(dataset.graph)
        self.allow_incomplete = False
        self.rule_subset = "all"
        self.rule_policy = "fresh"
        self.provenance = {"validation_sha256": "validation", "catalog_sha256": "rules", "neural_seed": 0,
                           "graph_sha256": "graph", "checkpoint_sha256": "neural"}
        self.neural_hash = "neural"
        Path(output).mkdir(parents=True, exist_ok=True)

    def close(self):
        pass

    def symbolic(self, query, role):
        return self.predict(query)[1]

    def neural(self):
        return self

    def rules(self, role):
        return self

    def score_triples(self, triples):
        return np.asarray([float(int(h) - int(t)) for h, _, t in triples]), np.ones(len(triples), dtype=bool)


class TestHybrid(TestCase):
    def setUp(self):
        graph = TrainGraph((("A", "r", "D"),), tuple("ABCD"), ("r",))
        self.inputs = type("Inputs", (), {"graph": graph, "features": FeatureBuilder(graph)})()
        self.query = ModelQuery("A", "r", "tail")
        self.neural = prediction((("C", .9), ("A", 1.), ("D", .2), ("B", .1)))
        self.symbolic = prediction((("B", 1.), ("C", .9), ("D", .2), ("A", .1)), symbolic=True)

    def test_candidate_alignment_normalization_and_promotion(self):
        batch = self.inputs.features.align(self.neural, self.symbolic)
        self.assertEqual(batch.neural.tolist(), [1., .1, .9, .2])
        self.assertEqual(batch.rule_rank.tolist(), [4, 1, 2, 3])
        matrix = self.inputs.features.matrix(self.query, batch)
        self.assertEqual(matrix.shape, (4, len(FEATURES)))
        for model in ({"kind": "weighted", "alpha": .5}, {"kind": "rrf", "alpha": .5, "k": 10.}):
            fused = Hybrid(self.inputs, model).prediction(self.query, self.neural, self.symbolic)
            self.assertEqual(max(fused.candidates, key=lambda pair: pair[1])[0], "C")
        np.testing.assert_array_equal(minmax(np.ones(4)), np.zeros(4))
        np.testing.assert_allclose(minmax(np.array([-1e308, 0, 1e308])), [0, .5, 1])

    def test_missing_incomplete_and_tied_scores(self):
        empty = prediction((), symbolic=True)
        model = {"kind": "weighted", "alpha": 0.}
        batch = self.inputs.features.align(self.neural, empty)
        np.testing.assert_array_equal(scores(model, batch), minmax(batch.neural))
        partial = prediction((("B", 1.),), symbolic=True, certified=False)
        self.assertRaisesRegex(ValueError, "certified", Hybrid(self.inputs, model).prediction,
                               self.query, self.neural, partial)
        result = Hybrid(self.inputs, model, allow_incomplete=True).prediction(self.query, self.neural, partial)
        self.assertTrue(result.full_ranking)
        self.assertFalse(result.metadata["symbolic_support_certified"])
        bad = prediction((("B", 9.),))
        self.assertRaisesRegex(ValueError, "full-universe", self.inputs.features.align, bad, empty)
        dup = prediction((("B", 1.), ("B", .5)), symbolic=True)
        self.assertRaisesRegex(ValueError, "Duplicate", self.inputs.features.align, self.neural, dup)
        tied = prediction(zip("DCBA", [1.] * 4))
        output = Hybrid(self.inputs, model).prediction(self.query, tied, empty)
        self.assertEqual(output.candidates, [(e, 0.) for e in "ABCD"])

    def test_gold_changes_only_evaluator_filtering(self):
        triples = (("A", "r", "B"), ("A", "r", "C"))
        tail = [q for q in queries(triples) if q.direction == "tail"]
        h = Hybrid(self.inputs, {"kind": "rrf", "alpha": .5, "k": 10.})
        raw = [h.prediction(q.model_input, self.neural, self.symbolic) for q in tail]
        self.assertEqual(raw[0], raw[1])
        filters = FilterIndex(triples)
        outputs = [rank_prediction(q, pred, self.inputs.graph.entities, filters) for q, pred in zip(tail, raw)]
        self.assertNotEqual(outputs[0]["top_predictions"], outputs[1]["top_predictions"])
        with self.assertRaises(TypeError):
            h.prediction(tail[0], self.neural, self.symbolic)

    def test_cache_reuses_only_masked_key(self):
        with TemporaryDirectory() as directory:
            cache = Cache(Path(directory) / "cache.db")
            backend = type("Backend", (), {"predict": lambda _, q: self.neural})()
            self.assertEqual(cache.prediction("model", self.query, lambda: backend), self.neural)
            self.assertEqual(cache.prediction("model", self.query, self.fail), self.neural)
            self.assertRaises(TypeError, cache.prediction, "model", next(queries((("A", "r", "B"),))), self.fail)
            cache.close()


def fixture():
    entities = tuple(str(i) for i in range(20))
    graph = TrainGraph(tuple((e, "r", e) for e in entities), entities, ("r",))
    valid = tuple((str(i), "r", str(i + 1)) for i in range(0, 16, 2)) + (("0", "r", "3"),)
    negatives = tuple((t, r, h) for h, r, t in valid)
    test = (("0", "r", "5"), ("2", "r", "7"), ("17", "r", "18"))
    return Dataset(graph, valid, test, negatives, tuple((t, r, h) for h, r, t in test),
                   {"excerpt": False, "sha256": {"valid": "validation", "test": "test",
                                                 "valid_negatives": "negatives", "test_negatives": "test negatives"}})


class TestHybridProtocol(TestCase):
    def test_grouped_multi_positive_and_calibration_holdout(self):
        data = fixture()
        assigned = validation_folds(data.valid, data.valid_negatives)
        for triples in (data.valid, data.valid_negatives):
            qs = iter(queries(triples, "valid"))
            for head, tail in zip(qs, qs):
                self.assertEqual(assigned[query_key(head.model_input)], assigned[query_key(tail.model_input)])
        self.assertEqual(assigned[("1", "r", "head")], assigned[("3", "r", "head")])
        inputs = DemoInputs(data.graph)
        options = dict(alphas=(.5,), rank_constants=(10.,), strengths=(.1,), hard=6, uniform=6)
        lock = fit_hybrid(inputs, data.valid, data.valid_negatives, **options)
        self.assertEqual(lock, fit_hybrid(inputs, data.valid, data.valid_negatives, **options))
        positives, negatives = calibration_triples(data.valid, data.valid_negatives, assigned, lock["calibration_fold"])
        self.assertTrue(positives and negatives)
        self.assertEqual(set(lock["models"]), {"weighted", "rrf", "learned"})
        self.assertEqual(lock["models"]["learned"]["features"], list(FEATURES))

    def test_staged_workflow_and_all_six_experiments(self):
        data = fixture()
        config = {"mode": "development", "experiments": "ABCDEF",
                  "training": {"hard": 6, "uniform": 6, "alphas": [.5], "strengths": [.1], "rank_constants": [10.]}}
        with TemporaryDirectory() as directory, patch.object(workflow, "Inputs", WorkflowInputs):
            root = Path(directory) / "run"
            class ValidationOnly:
                graph, valid, valid_negatives, provenance = data.graph, data.valid, data.valid_negatives, data.provenance

                @property
                def test(self):
                    raise AssertionError("Test accessed during fitting")

                @property
                def test_negatives(self):
                    raise AssertionError("Test negatives accessed during fitting")

            with self.assertRaises(FileNotFoundError):
                workflow.evaluate(data, config, root)
            locked = workflow.fit(ValidationOnly(), config, root)
            self.assertEqual(workflow.fit(ValidationOnly(), config, root), locked)
            lock_hash = digest(root / "hybrid-lock.json")
            result = workflow.evaluate(data, config, root)
            self.assertEqual(result["lock_sha256"], lock_hash)
            self.assertEqual(set(result["experiments"]), set("ABCDEF"))
            self.assertEqual(workflow.evaluate(data, config, root), result)
            self.assertIsNone(result["metrics"]["rules"]["mrr_exact"])
            self.assertEqual(result["metrics"]["hybrid"]["n_queries"], len(data.test) * 2)
            self.assertEqual(result["experiments"]["E"]["classification"]["hybrid"]["n_abstained"], 0)
            self.assertEqual(result["experiments"]["E"]["noise_status"], "unexecuted")
            mask = next(queries(data.test)).model_input
            self.assertEqual(workflow.predict(data, config, root, mask, 3),
                             workflow.predict(data, config, root, mask, 3))
            manifest = Path(directory) / "study.json"
            write_json(manifest, {"cells": [{"name": "treatment", "output": str(root)},
                                           {"name": "control", "output": str(root)}],
                                   "contrasts": [{"name": "identical", "experiment": "D",
                                                  "treatment": ["treatment"], "control": ["control"]}]})
            self.assertEqual(report(manifest, Path(directory) / "report")["complete"], 2)

    def test_protocol_refuses_partial_benchmark(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            write_json(path, {"limit_facts": 2})
            self.assertRaisesRegex(ValueError, "full splits", workflow.config_for, path)
