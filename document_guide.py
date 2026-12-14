"""Guia de captura de documentos asistida por el modelo YOLO del servidor.

El cliente no ejecuta ningun modelo. Envia frames reducidos y recibe codigos de
guia, geometria normalizada y un token firmado que conserva el estado necesario
entre peticiones. No se guarda una sesion en memoria porque Gunicorn atiende con
varios workers: el token es la sesion y viaja firmado en cada respuesta.
"""

import hashlib
import hmac
import math
import time
from copy import deepcopy
from uuid import uuid4

import cv2
import jwt
import numpy as np

GUIDE_TARGET_RECT = {"x1": 0.06, "y1": 0.08, "x2": 0.94, "y2": 0.92}
GUIDE_SCALE_TOLERANCE = 0.12
GUIDE_MAX_CENTER_OFFSET = 0.18
GUIDE_MIN_LUMINANCE = 45
GUIDE_MAX_LUMINANCE = 215
GUIDE_MAX_GLARE_RATIO = 0.04
GUIDE_MIN_SHARPNESS = 40

GUIDE_CONFIDENCE = 0.25
GUIDE_IOU = 0.45
GUIDE_STABLE_MS = 1200
GUIDE_SESSION_TTL_SECONDS = 180
GUIDE_MODEL_WAIT_SECONDS = 2.0

MAX_FRAME_BYTES = 1_500_000
MAX_CAPTURE_BYTES = 8_000_000
MIN_IMAGE_DIMENSION = 160
MAX_IMAGE_DIMENSION = 4096
MAX_LONG_EDGE = 1280
MIN_LONG_EDGE = 320

GUIDE_AUDIENCE = "document-guide"
GUIDE_PURPOSE = "document_guide"
GUIDE_ALGORITHM = "HS256"

# Perfiles de documento. Deben coincidir con los que usa la guia local que se
# conserva en el frontend mientras se prepara el modelo ligero.
GUIDE_PROFILES = {
    "COL": {
        "CEDULA DE CIUDADANIA": {
            "anverso": {
                "containers": ["CEDULA_CIUDADANIA_FRONTAL", "CEDULA_DIGITAL_FRONTAL"],
            },
            "reverso": {
                "containers": [
                    "CEDULA_CIUDADANIA_REVERSO",
                    "CEDULA_CIUDADANIA_REVERSOs",
                    "CEDULA_DIGITAL_REVERSO",
                    "CEDULA_DIGITAL_REVERSOs",
                ],
            },
        },
        "CEDULA DIGITAL": {
            "anverso": {
                "containers": ["CEDULA_CIUDADANIA_FRONTAL", "CEDULA_DIGITAL_FRONTAL"],
            },
            "reverso": {
                "containers": [
                    "CEDULA_CIUDADANIA_REVERSO",
                    "CEDULA_CIUDADANIA_REVERSOs",
                    "CEDULA_DIGITAL_REVERSO",
                    "CEDULA_DIGITAL_REVERSOs",
                ],
            },
        },
        "CEDULA DE EXTRANJERIA": {
            "anverso": {"containers": ["CEDULA_EXTRANJERIA_FRONTAL"]},
            "reverso": {"containers": ["CEDULA_EXTRANJERIA_REVERSO"]},
        },
        "PASAPORTE": {
            "anverso": {"containers": ["PASAPORTE"]},
        },
    },
    "HND": {
        "DNI": {
            "anverso": {"containers": ["dni_anverso"]},
            "reverso": {"containers": ["dni_reverso"]},
        },
    },
}

DOCUMENT_CONTAINERS = {
    "COL": [
        "CEDULA_CIUDADANIA_FRONTAL",
        "CEDULA_CIUDADANIA_REVERSO",
        "CEDULA_CIUDADANIA_REVERSOs",
        "CEDULA_DIGITAL_FRONTAL",
        "CEDULA_DIGITAL_REVERSO",
        "CEDULA_DIGITAL_REVERSOs",
        "CEDULA_EXTRANJERIA_FRONTAL",
        "CEDULA_EXTRANJERIA_REVERSO",
        "PASAPORTE",
    ],
    "HND": ["dni_anverso", "dni_reverso"],
}


class GuideTokenError(Exception):
    """El token de guia no es valido, expiro o es de otra sesion."""


class GuideInferenceBusy(Exception):
    """El modelo esta atendiendo otra peticion en este worker."""


def normalize_document_type(value):
    """Normaliza el tipo igual que el frontend (sin acentos ni separadores)."""
    if not value:
        return ""
    import unicodedata

    text = unicodedata.normalize("NFD", str(value))
    text = "".join(char for char in text if unicodedata.category(char) != "Mn")
    return " ".join(text.upper().replace("_", " ").split())


def get_guide_profile(country, document_type, side):
    country = str(country or "").upper()
    document_type = normalize_document_type(document_type)
    side = str(side or "").lower()
    profile = GUIDE_PROFILES.get(country, {}).get(document_type, {}).get(side)
    return profile


def _clamp(value, minimum, maximum):
    return min(maximum, max(minimum, value))


def compute_frame_quality(image):
    """Metrica de calidad con la misma base que la guia local.

    Se lleva la imagen a un cuadrado de 640 con relleno negro, igual que la
    entrada del detector del navegador. Asi la nitidez no depende del tamano
    con el que el cliente envio el frame.
    """
    if image is None or getattr(image, "size", 0) == 0:
        return {"luminance": 0.0, "glareRatio": 0.0, "sharpness": 0.0, "sampleSize": 0}

    size = 640
    height, width = image.shape[:2]
    scale = min(size / max(width, 1), size / max(height, 1))
    new_width = max(1, int(round(width * scale)))
    new_height = max(1, int(round(height * scale)))
    resized = cv2.resize(image, (new_width, new_height), interpolation=cv2.INTER_AREA)
    canvas = np.zeros((size, size, 3), dtype=np.uint8)
    offset_x = (size - new_width) // 2
    offset_y = (size - new_height) // 2
    canvas[offset_y:offset_y + new_height, offset_x:offset_x + new_width] = resized

    gray = cv2.cvtColor(canvas, cv2.COLOR_BGR2GRAY).astype(np.float32)
    luminance = float(gray.mean())
    bgr = canvas.astype(np.uint8)
    glare_ratio = float(
        np.mean((bgr[:, :, 0] > 245) & (bgr[:, :, 1] > 245) & (bgr[:, :, 2] > 245))
    )

    # Laplaciano de 4 vecinos con el mismo muestreo cada dos pixeles de la
    # implementacion del frontend. Se vectoriza para no recorrer 640x640 en
    # Python en cada frame.
    laplacian = (
        -4.0 * gray[1:-1, 1:-1]
        + gray[1:-1, :-2]
        + gray[1:-1, 2:]
        + gray[:-2, 1:-1]
        + gray[2:, 1:-1]
    )[::2, ::2]
    sharpness = float(np.var(laplacian)) if laplacian.size else 0.0
    return {
        "luminance": luminance,
        "glareRatio": glare_ratio,
        "sharpness": sharpness,
        "sampleSize": size * size,
    }


def normalize_detection(detection, width, height):
    box = detection["box"]
    return {
        "label": detection["label"],
        "confidence": float(detection.get("confidence", 0.0)),
        "box": {
            "x1": _clamp(float(box[0]) / max(width, 1), 0.0, 1.0),
            "y1": _clamp(float(box[1]) / max(height, 1), 0.0, 1.0),
            "x2": _clamp(float(box[2]) / max(width, 1), 0.0, 1.0),
            "y2": _clamp(float(box[3]) / max(height, 1), 0.0, 1.0),
        },
    }


def _union_box(boxes):
    return {
        "x1": min(box["x1"] for box in boxes),
        "y1": min(box["y1"] for box in boxes),
        "x2": max(box["x2"] for box in boxes),
        "y2": max(box["y2"] for box in boxes),
    }


def _no_fit():
    return {
        "state": "unknown",
        "scaleRatio": 0,
        "scalePercent": 0,
        "closeness": 0,
        "tolerance": GUIDE_SCALE_TOLERANCE,
        "overflow": {"left": 0, "right": 0, "top": 0, "bottom": 0},
    }


def assess_document_fit(box, target=None, tolerance=GUIDE_SCALE_TOLERANCE):
    target = target or GUIDE_TARGET_RECT
    box_width = max(0.0, float(box["x2"]) - float(box["x1"]))
    box_height = max(0.0, float(box["y2"]) - float(box["y1"]))
    target_width = max(0.0, float(target["x2"]) - float(target["x1"]))
    target_height = max(0.0, float(target["y2"]) - float(target["y1"]))
    if box_width <= 0 or box_height <= 0 or target_width <= 0 or target_height <= 0:
        return _no_fit()

    scale_ratio = max(box_width / target_width, box_height / target_height)
    if scale_ratio < 1 - tolerance:
        state = "too_far"
    elif scale_ratio > 1 + tolerance:
        state = "too_close"
    else:
        state = "aligned"

    closeness = _clamp(1 - abs(scale_ratio - 1) / (1 - tolerance), 0.0, 1.0)
    overflow = {
        "left": max(0.0, target["x1"] - box["x1"]) / target_width,
        "right": max(0.0, box["x2"] - target["x2"]) / target_width,
        "top": max(0.0, target["y1"] - box["y1"]) / target_height,
        "bottom": max(0.0, box["y2"] - target["y2"]) / target_height,
    }
    return {
        "state": state,
        "scaleRatio": scale_ratio,
        "scalePercent": round(scale_ratio * 100),
        "closeness": closeness,
        "tolerance": tolerance,
        "overflow": overflow,
    }


def _wrong_side(labels, expected_side):
    lowered = [str(label).lower() for label in labels]
    looks_like_back = any(label.endswith("reverso") or label.endswith("reversos") for label in lowered) or "dni_reverso" in lowered
    looks_like_front = any(label.endswith("frontal") for label in lowered) or "dni_anverso" in lowered
    if expected_side == "anverso" and looks_like_back:
        return "wrong_side"
    if expected_side == "reverso" and looks_like_front:
        return "wrong_side"
    return None


def evaluate_guide(country, document_type, side, detections, quality, target=None, tolerance=GUIDE_SCALE_TOLERANCE):
    """Calcula el estado de guia a partir de detecciones ya normalizadas."""
    country = str(country or "").upper()
    side = str(side or "").lower()
    profile = get_guide_profile(country, document_type, side)
    if profile is None:
        raise ValueError("document_guide_unavailable")

    labels = [detection["label"] for detection in detections]
    # El modelo y la base pueden entregar los labels en distinto casing segun
    # el pais (Colombia en mayusculas, Honduras en minusculas). La comparacion
    # no debe depender de eso.
    expected_containers = {str(label).lower() for label in profile["containers"]}
    expected = [detection for detection in detections if str(detection["label"]).lower() in expected_containers]
    all_containers = {str(label).lower() for label in DOCUMENT_CONTAINERS.get(country, [])}
    any_container = [detection for detection in detections if str(detection["label"]).lower() in all_containers]
    container_boxes = [
        {"label": detection["label"], "box": detection["box"]} for detection in any_container
    ]
    result = {
        "code": "no_document",
        "canCapture": False,
        "fit": _no_fit(),
        "documentBox": None,
        "containerBoxes": container_boxes,
    }

    if not expected:
        if any_container:
            result["code"] = _wrong_side(labels, side) or "wrong_document"
        return result

    if len(expected) > 1:
        result["code"] = "multiple_documents"
        return result

    box = _union_box([detection["box"] for detection in expected])
    result["documentBox"] = box
    fit = assess_document_fit(box, target=target, tolerance=tolerance)
    result["fit"] = fit

    center_x = (box["x1"] + box["x2"]) / 2
    center_y = (box["y1"] + box["y2"]) / 2
    use_target = target or GUIDE_TARGET_RECT
    target_center_x = (use_target["x1"] + use_target["x2"]) / 2
    target_center_y = (use_target["y1"] + use_target["y2"]) / 2
    offset_x = abs(center_x - target_center_x)
    offset_y = abs(center_y - target_center_y)
    touches_edge = box["x1"] < 0.01 or box["y1"] < 0.01 or box["x2"] > 0.99 or box["y2"] > 0.99

    if touches_edge:
        result["code"] = "out_of_frame"
    elif fit["state"] == "too_far":
        result["code"] = "too_far"
    elif fit["state"] == "too_close":
        result["code"] = "too_close"
    elif offset_x > GUIDE_MAX_CENTER_OFFSET or offset_y > GUIDE_MAX_CENTER_OFFSET:
        result["code"] = "off_center"
    elif quality:
        if quality["luminance"] < GUIDE_MIN_LUMINANCE:
            result["code"] = "dark"
        elif quality["luminance"] > GUIDE_MAX_LUMINANCE:
            result["code"] = "bright"
        elif quality["glareRatio"] > GUIDE_MAX_GLARE_RATIO:
            result["code"] = "glare"
        elif math.isfinite(quality["sharpness"]) and quality["sharpness"] < GUIDE_MIN_SHARPNESS:
            result["code"] = "blurry"
        else:
            result["code"] = "ready"
            result["canCapture"] = True
    else:
        result["code"] = "ready"
        result["canCapture"] = True

    return result


def _signing_key(secret_key):
    if not secret_key:
        raise GuideTokenError("missing_guide_signing_key")
    return hmac.new(
        str(secret_key).encode("utf-8"),
        b"document-guide-session-v1",
        hashlib.sha256,
    ).digest()


def issue_guide_token(secret_key, country, document_type, side, model_version, target=None, now=None, ttl=GUIDE_SESSION_TTL_SECONDS):
    now = float(now if now is not None else time.time())
    session_id = uuid4().hex
    payload = {
        "aud": GUIDE_AUDIENCE,
        "purpose": GUIDE_PURPOSE,
        "sid": session_id,
        "country": str(country).upper(),
        "doc": normalize_document_type(document_type),
        "side": str(side).lower(),
        "modelVersion": str(model_version or ""),
        "target": deepcopy(target or GUIDE_TARGET_RECT),
        "stableSince": None,
        "iat": int(now),
        "exp": int(now + ttl),
    }
    token = jwt.encode(payload, _signing_key(secret_key), algorithm=GUIDE_ALGORITHM)
    return session_id, token, payload["exp"]


def verify_guide_token(token, secret_key, session_id=None):
    if not token:
        raise GuideTokenError("missing_guide_token")
    try:
        claims = jwt.decode(
            token,
            _signing_key(secret_key),
            algorithms=[GUIDE_ALGORITHM],
            audience=GUIDE_AUDIENCE,
        )
    except jwt.ExpiredSignatureError as error:
        raise GuideTokenError("guide_session_expired") from error
    except jwt.InvalidTokenError as error:
        raise GuideTokenError("invalid_guide_token") from error

    if claims.get("purpose") != GUIDE_PURPOSE or not claims.get("sid"):
        raise GuideTokenError("invalid_guide_token")
    if session_id and claims.get("sid") != session_id:
        raise GuideTokenError("guide_session_mismatch")
    if not get_guide_profile(claims.get("country"), claims.get("doc"), claims.get("side")):
        raise GuideTokenError("document_guide_unavailable")
    return claims


def renew_guide_token(claims, secret_key, stable_since):
    payload = deepcopy(claims)
    payload["stableSince"] = stable_since
    return jwt.encode(payload, _signing_key(secret_key), algorithm=GUIDE_ALGORITHM)


def extract_normalized_detections(image, detections):
    height, width = image.shape[:2]
    return [normalize_detection(detection, width, height) for detection in detections]


def update_stability(claims, code, now=None, stable_ms=GUIDE_STABLE_MS):
    """Actualiza stableSince y devuelve (stable_since, puedo_capturar)."""
    now = float(now if now is not None else time.time())
    if code != "ready":
        return None, False
    stable_since = claims.get("stableSince")
    if stable_since is None:
        stable_since = now
    return stable_since, (now - float(stable_since)) * 1000.0 >= stable_ms


def target_from_claims(claims):
    target = claims.get("target") or GUIDE_TARGET_RECT
    required = ("x1", "y1", "x2", "y2")
    if any(not isinstance(target.get(key), (int, float)) for key in required):
        return deepcopy(GUIDE_TARGET_RECT)
    return {key: float(target[key]) for key in required}
