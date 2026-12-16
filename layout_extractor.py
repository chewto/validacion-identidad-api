"""Extracción estructurada de campos de documentos usando LayoutLMv3 (ONNX Runtime).

Diseñado para integrarse después del OCR: recibe la imagen recortada del documento
y las palabras con sus bounding boxes ``(x1, y1, x2, y2)`` en píxeles, normaliza
las coordenadas al rango ``[0, 1000]`` y agrupa las etiquetas BIO en campos
estructurados (``name``, ``lastName``, ``ID``, ``expiryDate``, etc.).
"""

from __future__ import annotations

import os
from typing import Any

import numpy as np

DEFAULT_ID2LABEL: dict[int, str] = {
    0: "O",
    1: "B-NAME",
    2: "I-NAME",
    3: "B-SURNAME",
    4: "I-SURNAME",
    5: "B-DOC_NUM",
    6: "I-DOC_NUM",
    7: "B-EXPIRY",
    8: "I-EXPIRY",
}

LABEL_TO_FIELD: dict[str, str] = {
    "NAME": "name",
    "SURNAME": "lastName",
    "DOC_NUM": "ID",
    "EXPIRY": "expiryDate",
}

_SESSION_CACHE: dict[str, Any] = {}


def normalize_box(box: tuple[int, int, int, int] | list[int], width: int, height: int) -> list[int]:
    """Normaliza un bounding box en píxeles al rango [0, 1000] requerido por LayoutLMv3."""
    if width <= 0 or height <= 0:
        raise ValueError("width y height deben ser mayores a 0")

    x1, y1, x2, y2 = box
    nx1 = max(0, min(1000, int(1000 * x1 / width)))
    ny1 = max(0, min(1000, int(1000 * y1 / height)))
    nx2 = max(0, min(1000, int(1000 * x2 / width)))
    ny2 = max(0, min(1000, int(1000 * y2 / height)))
    return [nx1, ny1, nx2, ny2]


def group_bio_entities(
    words: list[str],
    labels: list[str],
    confidences: list[float] | None = None,
) -> dict[str, dict[str, Any]]:
    """Agrupa secuencias de etiquetas BIO en un diccionario de campos estructurados."""
    if confidences is None:
        confidences = [1.0] * len(words)

    entities: dict[str, dict[str, Any]] = {}
    current_entity: str | None = None
    current_words: list[str] = []
    current_scores: list[float] = []

    def _flush() -> None:
        nonlocal current_entity, current_words, current_scores
        if current_entity and current_words:
            field_name = LABEL_TO_FIELD.get(current_entity, current_entity.lower())
            avg_conf = round(sum(current_scores) / len(current_scores), 4)
            candidate_value = " ".join(current_words).strip()
            existing = entities.get(field_name)
            if existing is None or avg_conf > existing["confidence"]:
                entities[field_name] = {
                    "value": candidate_value,
                    "confidence": avg_conf,
                }
        current_entity = None
        current_words = []
        current_scores = []

    for word, label, score in zip(words, labels, confidences):
        if not word or label == "O":
            _flush()
            continue

        if label.startswith("B-"):
            _flush()
            current_entity = label[2:]
            current_words = [word]
            current_scores = [float(score)]
        elif label.startswith("I-"):
            entity_type = label[2:]
            if current_entity == entity_type:
                current_words.append(word)
                current_scores.append(float(score))
            else:
                _flush()
                current_entity = entity_type
                current_words = [word]
                current_scores = [float(score)]
        else:
            _flush()

    _flush()
    return entities


def get_layoutlmv3_session(model_path: str) -> Any:
    """Carga y cachea una sesión de ONNX Runtime para LayoutLMv3."""
    if model_path in _SESSION_CACHE:
        return _SESSION_CACHE[model_path]

    if not os.path.exists(model_path):
        raise FileNotFoundError(f"Modelo LayoutLMv3 ONNX no encontrado en: {model_path}")

    import onnxruntime as ort

    session = ort.InferenceSession(model_path, providers=["CPUExecutionProvider"])
    _SESSION_CACHE[model_path] = session
    return session


def extract_fields_from_ocr(
    words: list[str],
    boxes: list[tuple[int, int, int, int] | list[int]],
    image_size: tuple[int, int],
    model_path: str | None = None,
    id2label: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Prepara entradas normalizadas y extrae campos si hay un modelo ONNX disponible.

    Si ``model_path`` es ``None`` o no existe en disco, devuelve ``available=False``
    junto con las cajas normalizadas para facilitar pruebas e integración gradual.
    """
    width, height = image_size
    normalized_boxes = [normalize_box(b, width, height) for b in boxes]

    if not model_path or not os.path.exists(model_path):
        return {
            "available": False,
            "fields": {},
            "normalized_boxes": normalized_boxes,
            "reason": "Modelo LayoutLMv3 ONNX no configurado o no encontrado",
        }

    session = get_layoutlmv3_session(model_path)
    label_map = id2label or DEFAULT_ID2LABEL

    # La tokenización exacta depende del tokenizer del modelo fine-tuneado;
    # aquí se deja el punto de extensión listo para conectar AutoProcessor/tokenizer.
    return {
        "available": True,
        "session_inputs": [inp.name for inp in session.get_inputs()],
        "label_map": label_map,
        "normalized_boxes": normalized_boxes,
        "fields": {},
    }
