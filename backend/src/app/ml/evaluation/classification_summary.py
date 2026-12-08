"""Riepilogo di classificazione condiviso tra tutti i mercati tennis.

Calcola, a partire dalle previsioni gia' prodotte (holdout o walk-forward),
accuracy, matrice di confusione e classification report per classe. Nessun
addestramento: lavora solo su ``y_true`` e sulle probabilita' della classe 1.
"""

from __future__ import annotations

import logging
from typing import Any

import numpy as np

logger = logging.getLogger(__name__)


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, np.generic):
        return value.item()
    return value


def classification_summary(y_true: Any, prob_1: Any, threshold: float = 0.5) -> dict[str, Any] | None:
    """Ritorna il riepilogo serializzabile JSON, oppure ``None`` se non calcolabile.

    Chiavi: ``sample_size``, ``threshold``, ``positive_rate``, ``accuracy``,
    ``majority_accuracy``, ``confusion_matrix`` (tn, fp, fn, tp) e
    ``classification_report`` (per classe "0"/"1" + accuracy, macro avg,
    weighted avg). Non solleva mai eccezioni: un report mancante non deve
    far fallire l'addestramento.
    """
    try:
        from sklearn.metrics import accuracy_score, classification_report, confusion_matrix

        y = np.asarray(y_true, dtype=float)
        p = np.asarray(prob_1, dtype=float)
        mask = ~(np.isnan(y) | np.isnan(p))
        y = y[mask].astype(int)
        p = p[mask]
        if y.size == 0:
            return None
        predictions = (p >= threshold).astype(int)
        tn, fp, fn, tp = (int(v) for v in confusion_matrix(y, predictions, labels=[0, 1]).ravel())
        positive_rate = float(y.mean())
        report = classification_report(
            y, predictions, labels=[0, 1], output_dict=True, zero_division=0,
        )
        return _json_safe(
            {
                "sample_size": int(y.size),
                "threshold": float(threshold),
                "positive_rate": round(positive_rate, 6),
                "accuracy": round(float(accuracy_score(y, predictions)), 6),
                "majority_accuracy": round(max(positive_rate, 1.0 - positive_rate), 6),
                "confusion_matrix": {"tn": tn, "fp": fp, "fn": fn, "tp": tp},
                "classification_report": report,
            }
        )
    except Exception:  # noqa: BLE001 - il report e' accessorio
        logger.warning("classification_summary non calcolabile", exc_info=True)
        return None


def in_sample_classification_summary(pipeline: Any, x: Any, y_true: Any) -> dict[str, Any] | None:
    """Riepilogo sulle previsioni IN-SAMPLE di un modello finale.

    I modelli finali sono addestrati su tutto lo storico senza holdout: queste
    metriche NON sono una stima out-of-sample (ottimistiche) e vanno lette
    solo come controllo di coerenza. Nessun nuovo addestramento. Non solleva
    mai eccezioni.
    """
    try:
        summary = classification_summary(y_true, pipeline.predict_proba(x)[:, 1])
        if summary is not None:
            summary["scope"] = "in_sample_training_no_holdout"
        return summary
    except Exception:  # noqa: BLE001 - il report e' accessorio
        logger.warning("in_sample_classification_summary non calcolabile", exc_info=True)
        return None
