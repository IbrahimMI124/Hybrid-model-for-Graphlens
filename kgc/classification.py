"""Hard-negative discrimination; calibration and threshold selection use VALID only."""
import time
import numpy as np


def fit_calibration(scores, supported, labels):
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import balanced_accuracy_score
    from sklearn.preprocessing import StandardScaler

    if not np.isfinite(scores).all():
        raise ValueError("Nonfinite validation classification score")
    scaler = StandardScaler().fit(scores.reshape(-1, 1))
    x = scaler.transform(scores.reshape(-1, 1))
    calibrator = LogisticRegression(C=1., random_state=0).fit(x, labels)
    probabilities = calibrator.predict_proba(x)[:, 1]
    candidates = np.unique(np.r_[0., probabilities[supported], 1.])
    eligible = supported.any() and len(set(labels[supported])) == 2

    def objective(threshold):
        accuracy = (balanced_accuracy_score(labels[supported], probabilities[supported] >= threshold)
                    if eligible else float("-inf"))
        return accuracy, -abs(float(threshold) - .5)

    threshold = max(candidates, key=objective)
    return {"threshold": float(threshold), "n_validation": len(labels),
            "threshold_selection": "validation covered balanced accuracy; abstain when unsupported",
            "validation_selection_status": ("available" if eligible else
                "insufficient covered validation classes; exploratory only"),
            "calibration": {"method": "validation StandardScaler + logistic (C=1)",
                            "mean": scaler.mean_.tolist(), "scale": scaler.scale_.tolist(),
                            "coef": calibrator.coef_.tolist(), "intercept": calibrator.intercept_.tolist()}}


def evaluate_scores(test, scores, supported, labels, fitted, unsupported_policy):
    from scipy.special import expit
    from sklearn.metrics import (roc_auc_score, average_precision_score, accuracy_score, f1_score,
                                 balanced_accuracy_score, brier_score_loss, precision_score, recall_score)

    if not np.isfinite(scores).all():
        raise ValueError("Nonfinite test classification score")
    calibration = fitted["calibration"]
    x = (scores - calibration["mean"][0]) / calibration["scale"][0]
    probabilities = expit(x * calibration["coef"][0][0] + calibration["intercept"][0])
    decision = probabilities >= fitted["threshold"]
    n_covered = int(supported.sum())
    covered_y, covered_decision = labels[supported], decision[supported]
    record = {**fitted, "n_test": len(test), "n_covered": n_covered,
              "n_abstained": len(test) - n_covered, "coverage": float(supported.mean()),
              "auroc_raw": float(roc_auc_score(labels, scores)),
              "average_precision_raw": float(average_precision_score(labels, scores)),
              "brier_calibrated_all": float(brier_score_loss(labels, probabilities)),
              "accuracy_on_covered": float(accuracy_score(covered_y, covered_decision)) if n_covered else None,
              "balanced_accuracy_on_covered": (float(balanced_accuracy_score(covered_y, covered_decision))
                                                 if len(np.unique(covered_y)) == 2 else None),
              "precision_on_covered": float(precision_score(covered_y, covered_decision, zero_division=0)) if n_covered else None,
              "recall_on_covered": float(recall_score(covered_y, covered_decision, zero_division=0)) if n_covered else None,
              "f1_on_covered": float(f1_score(covered_y, covered_decision, zero_division=0)) if n_covered else None,
              "overall_accuracy_uncovered_miss": float(((decision == labels) & supported).mean()),
              "unsupported_score_convention": unsupported_policy}
    rows = [{"head": h, "relation": r, "tail": t, "label": int(y), "raw_score": float(s),
             "calibrated_probability": float(p), "supported": bool(a),
             "prediction": int(d) if a else "abstain"}
            for (h, r, t), y, s, p, a, d in zip(test, labels, scores, probabilities, supported, decision)]
    return record, rows


def fit_backend_calibration(backend, positives, negatives):
    start = time.perf_counter()
    scores, supported = backend.score_triples(positives + negatives)
    validation_seconds = time.perf_counter() - start
    fitted = fit_calibration(scores, supported, np.r_[np.ones(len(positives)), np.zeros(len(negatives))])
    return {**fitted, "validation_score_seconds": validation_seconds}


def evaluate_backend_classification(backend, positives, negatives, fitted, unsupported_policy):
    test = positives + negatives
    start = time.perf_counter()
    scores, supported = backend.score_triples(test)
    test_seconds = time.perf_counter() - start
    record, rows = evaluate_scores(test, scores, supported,
                                   np.r_[np.ones(len(positives)), np.zeros(len(negatives))],
                                   fitted, unsupported_policy)
    return {**record, "test_score_seconds": test_seconds}, rows


def calibrate_and_evaluate(backend, dataset):
    try:
        from sklearn.linear_model import LogisticRegression  # noqa: F401
    except ImportError as exc:
        raise RuntimeError("Install the analysis extra for classification") from exc
    fitted = fit_backend_calibration(backend, dataset.valid, dataset.valid_negatives)
    return evaluate_backend_classification(
        backend, dataset.test, dataset.test_negatives, fitted,
        "zero is abstention for rules, not a negative judgment; AUROC/AP include this fixed score")
