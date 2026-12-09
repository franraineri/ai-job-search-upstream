#!/usr/bin/env python3
"""Ranking classifier: decide without the LLM when the answer is clear, and send only doubtful jobs to it.

A logistic regression over the title embedding, trained on the gold set (tools/gold.py). Two cut points are chosen on
out-of-fold probabilities, so they describe unseen jobs:
  * below `lo`  no positive was lost in cross-validation: the job is scored by the keyword heuristic, no LLM call.
  * from `hi`   at least `precision` of the jobs above were positives: accepted without the LLM when the heuristic
                also shortlists it (two independent signals agree).
  * between     doubtful: the LLM decides, exactly as without the classifier.

    python3 tools/classifier.py train        # fit on the gold set, print cross-validated metrics, write reports/classifier.json
    python3 tools/classifier.py eval         # metrics only, nothing written
    python3 tools/classifier.py score "Quantum Software Engineer"

Switch: AI_JOB_SEARCH_CLASSIFIER=on|off (default off), or `ranker.py --classifier` / `--no-classifier`.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tools.logger import get_logger

logger = get_logger("classifier")

MODEL_PATH = ROOT_DIR / "reports" / "classifier.json"
MIN_POSITIVES = 15
FOLDS = 5
TARGET_PRECISION = 0.90
MIN_HIGH_SUPPORT = 5
LO_MARGIN = 0.02


def enabled() -> bool:
    return os.environ.get("AI_JOB_SEARCH_CLASSIFIER", "off").strip().lower() in {"on", "1", "true", "yes"}


def _np() -> Any:
    import numpy as np
    return np


def fit(X: Any, y: Any, l2: float = 0.5, iterations: int = 600, lr: float = 2.0) -> Tuple[Any, float]:
    """Class-balanced, L2-regularised logistic regression by full-batch gradient descent."""
    np = _np()
    n, d = X.shape
    pos = max(1.0, float(y.sum()))
    neg = max(1.0, float(n - y.sum()))
    sample_w = np.where(y == 1, n / (2 * pos), n / (2 * neg))
    w, b = np.zeros(d), 0.0
    for _ in range(iterations):
        z = np.clip(X @ w + b, -30, 30)
        p = 1 / (1 + np.exp(-z))
        err = (p - y) * sample_w
        w -= lr * (X.T @ err / n + l2 * w / n * 10)
        b -= lr * err.mean()
    return w, float(b)


def predict(X: Any, w: Any, b: float) -> Any:
    np = _np()
    return 1 / (1 + np.exp(-np.clip(X @ w + b, -30, 30)))


def auc(scores: Sequence[float], labels: Sequence[int]) -> float:
    pos = [s for s, l in zip(scores, labels) if l == 1]
    neg = [s for s, l in zip(scores, labels) if l == 0]
    if not pos or not neg:
        return float("nan")
    return sum((p > n) + 0.5 * (p == n) for p in pos for n in neg) / (len(pos) * len(neg))


def cross_validated(X: Any, y: Any, folds: int = FOLDS, seed: int = 7) -> Any:
    """Out-of-fold probability for every row, stratified so each fold holds positives."""
    np = _np()
    rng = np.random.default_rng(seed)
    assign = np.zeros(len(y), dtype=int)
    for cls in (0, 1):
        idx = np.where(y == cls)[0]
        rng.shuffle(idx)
        assign[idx] = np.arange(len(idx)) % folds
    oof = np.zeros(len(y))
    for k in range(folds):
        train, test = assign != k, assign == k
        w, b = fit(X[train], y[train])
        oof[test] = predict(X[test], w, b)
    return oof


def choose_cut_points(oof: Sequence[float], labels: Sequence[int]) -> Dict[str, float]:
    """`lo`: just under the lowest positive. `hi`: the lowest threshold whose precision reaches the target with enough support."""
    pos_scores = [s for s, l in zip(oof, labels) if l == 1]
    lo = max(0.0, min(pos_scores) - LO_MARGIN) if pos_scores else 0.0
    hi = 1.01
    for t in sorted({round(s, 4) for s in oof}):
        above = [l for s, l in zip(oof, labels) if s >= t]
        if len(above) >= MIN_HIGH_SUPPORT and sum(above) / len(above) >= TARGET_PRECISION:
            hi = t
            break
    return {"lo": lo, "hi": hi}


def routing_report(oof: Sequence[float], labels: Sequence[int], lo: float, hi: float) -> Dict[str, Any]:
    n = len(labels)
    low = [(s, l) for s, l in zip(oof, labels) if s < lo]
    high = [(s, l) for s, l in zip(oof, labels) if s >= hi]
    return {
        "jobs": n, "positives": int(sum(labels)),
        "auc": round(auc(oof, labels), 3),
        "low_zone": {"jobs": len(low), "share": round(len(low) / n, 3), "positives_lost": int(sum(l for _, l in low))},
        "high_zone": {"jobs": len(high), "share": round(len(high) / n, 3),
                      "precision": round(sum(l for _, l in high) / len(high), 3) if high else None},
        "llm_share": round(1 - (len(low) + len(high)) / n, 3),
    }


@dataclass
class Classifier:
    weights: List[float]
    bias: float
    lo: float
    hi: float
    meta: Dict[str, Any] = field(default_factory=dict)
    embedder: Any = None
    _warned: bool = False

    def probability(self, title: str) -> Optional[float]:
        """Probability the job is worth pursuing, or None when embeddings are unavailable."""
        from tools.prefilter import Embedder, job_text
        try:
            self.embedder = self.embedder or Embedder()
            vec = _unit(self.embedder.embed([job_text(title)])[0])
        except Exception as exc:
            if not self._warned:
                logger.warning(f"Classifier unavailable ({type(exc).__name__}: {exc}); every job goes to the usual path")
                self._warned = True
            return None
        np = _np()
        return float(predict(np.array([vec]), np.array(self.weights), self.bias)[0])

    def zone(self, title: str) -> Optional[str]:
        p = self.probability(title)
        if p is None:
            return None
        return "low" if p < self.lo else "high" if p >= self.hi else "doubtful"

    def save(self, path: Optional[Path] = None) -> None:
        path = path or MODEL_PATH
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"weights": [round(w, 6) for w in self.weights], "bias": self.bias, "lo": self.lo, "hi": self.hi, "meta": self.meta}), encoding="utf-8")

    @classmethod
    def load(cls, path: Optional[Path] = None, embedder: Any = None) -> Optional["Classifier"]:
        path = path or MODEL_PATH
        if not path.exists():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(data["weights"], data["bias"], data["lo"], data["hi"], data.get("meta", {}), embedder)
        except (ValueError, KeyError):
            return None


def _unit(vec: Sequence[float]) -> List[float]:
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


def dataset(labels: Sequence[Any], embedder: Any) -> Tuple[Any, Any]:
    from tools.prefilter import job_text
    np = _np()
    vectors = embedder.embed([job_text(l.title) for l in labels])
    X = np.array([_unit(v) for v in vectors])
    y = np.array([1 if l.label == "good" else 0 for l in labels])
    return X, y


def train(labels: Sequence[Any], embedder: Any = None) -> Tuple[Optional[Classifier], Dict[str, Any]]:
    """Fit on `labels`; returns (classifier or None when the data is too thin, report)."""
    from tools.prefilter import Embedder
    labels = [l for l in labels if l.title]
    positives = sum(l.label == "good" for l in labels)
    if positives < MIN_POSITIVES or positives == len(labels):
        return None, {"error": f"need at least {MIN_POSITIVES} good and some bad labels, have {positives} good of {len(labels)}"}
    embedder = embedder or Embedder()
    X, y = dataset(labels, embedder)
    oof = cross_validated(X, y)
    cuts = choose_cut_points(oof, y.tolist())
    report = routing_report(oof, y.tolist(), cuts["lo"], cuts["hi"])
    w, b = fit(X, y)
    clf = Classifier(w.tolist(), b, cuts["lo"], cuts["hi"], {"trained_on": len(labels), "positives": int(positives), "cv": report}, embedder)
    return clf, report


def _print(report: Dict[str, Any], cuts: Optional[Tuple[float, float]] = None) -> None:
    if "error" in report:
        print(report["error"])
        return
    print(f"labels: {report['jobs']} ({report['positives']} good)   cross-validated AUC: {report['auc']}")
    low, high = report["low_zone"], report["high_zone"]
    print(f"low zone   : {low['jobs']} jobs ({low['share']:.0%}) skip the LLM, positives lost: {low['positives_lost']}")
    print(f"high zone  : {high['jobs']} jobs ({high['share']:.0%}) precision {high['precision']}")
    print(f"doubtful   : {report['llm_share']:.0%} of jobs still go to the LLM")
    if cuts:
        print(f"cut points : lo={cuts[0]:.3f} hi={cuts[1]:.3f}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("train")
    sub.add_parser("eval")
    score = sub.add_parser("score")
    score.add_argument("title")
    args = parser.parse_args(argv)
    if args.cmd == "score":
        clf = Classifier.load()
        if clf is None:
            print("no trained model: run `tools/classifier.py train`")
            return 1
        p = clf.probability(args.title)
        print("unavailable" if p is None else f"p={p:.3f} zone={'low' if p < clf.lo else 'high' if p >= clf.hi else 'doubtful'} (lo={clf.lo:.3f} hi={clf.hi:.3f})")
        return 0
    from tools import gold
    from tools.db import get_db
    with get_db() as conn:
        labels = gold.build(conn)
    clf, report = train(labels)
    _print(report, (clf.lo, clf.hi) if clf else None)
    if clf and args.cmd == "train":
        clf.save()
        print(f"saved {MODEL_PATH}. Enable with AI_JOB_SEARCH_CLASSIFIER=on")
    return 0 if clf else 1


if __name__ == "__main__":
    sys.exit(main())
