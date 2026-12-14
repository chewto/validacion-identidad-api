"""Endpoints de guia de captura de documentos en tiempo real.

El modelo permanece en el servidor. El cliente envia frames reducidos y una
foto completa para confirmar la captura. La sesion es un token firmado porque
Gunicorn atiende con varios workers y no se comparte estado en memoria.
"""

import os
import time

import cv2
import numpy as np
from flask import Blueprint, jsonify, request

import document_detection
import request.controlador_db as controlador_db
from document_guide import (
    GUIDE_CONFIDENCE,
    GUIDE_IOU,
    GUIDE_MODEL_WAIT_SECONDS,
    GUIDE_SESSION_TTL_SECONDS,
    GUIDE_STABLE_MS,
    GUIDE_TARGET_RECT,
    MAX_CAPTURE_BYTES,
    MAX_FRAME_BYTES,
    MAX_IMAGE_DIMENSION,
    MAX_LONG_EDGE,
    MIN_IMAGE_DIMENSION,
    MIN_LONG_EDGE,
    GuideInferenceBusy,
    GuideTokenError,
    compute_frame_quality,
    evaluate_guide,
    get_guide_profile,
    issue_guide_token,
    renew_guide_token,
    target_from_claims,
    update_stability,
    verify_guide_token,
)
from utilities.token_utils import token_required

document_guide_bp = Blueprint('document_guide', __name__, url_prefix="/document/guide")

PROTOCOL_VERSION = 1


def _guide_secret():
  """Lee el secreto en el momento de la peticion para facilitar las pruebas."""
  return os.getenv("SECRET_KEY")


def _load_yolo_labels(country):
  row = controlador_db.selectData(
      '''SELECT yolo_labels FROM pki_validacion.pais AS pais
         WHERE pais.codigo = %s''',
      (country,),
  )
  if not row or not row[0]:
    raise ValueError("missing_yolo_labels")
  return [label.strip() for label in str(row[0]).split(',') if label.strip()]


def _read_uploaded_image(field_name, max_bytes):
  upload = request.files.get(field_name)
  if upload is None:
    raise ValueError("missing_image")
  content = upload.read(max_bytes + 1)
  if not content:
    raise ValueError("empty_image")
  if len(content) > max_bytes:
    raise ValueError("image_too_large")
  image = cv2.imdecode(np.frombuffer(content, np.uint8), cv2.IMREAD_COLOR)
  if image is None:
    raise ValueError("invalid_image")
  height, width = image.shape[:2]
  if min(width, height) < MIN_IMAGE_DIMENSION or max(width, height) > MAX_IMAGE_DIMENSION:
    raise ValueError("invalid_dimensions")
  return image


def _error(message, status=400, code=None, headers=None):
  body = {"ok": False, "code": code or message, "message": message}
  response = jsonify(body)
  response.status_code = status
  if headers:
    response.headers.extend(headers)
  return response


def _token_error(error):
  code = str(error)
  if code == "guide_session_expired":
    return _error("La sesión de guía expiró.", 410, code)
  return _error("La sesión de guía no es válida.", 410, code)


def _claims(session_id, token):
  return verify_guide_token(token, _guide_secret(), session_id=session_id)


def _run_detection(image, labels, country, wait_timeout):
  try:
    detections = document_detection.detectDocumentObjects(
        image,
        labels,
        country,
        confidence=GUIDE_CONFIDENCE,
        iou=GUIDE_IOU,
        waitTimeout=wait_timeout,
    )
  except document_detection.ModelBusyError as error:
    raise GuideInferenceBusy(str(error)) from error
  return detections


def _build_detection_payload(detections):
  crops = []
  for detection in detections:
    box = detection["box"]
    crops.append({
      "etiqueta": detection["label"],
      "recorte": {
        "left": int(box["x1"]),
        "top": int(box["y1"]),
        "right": int(box["x2"]),
        "bottom": int(box["y2"]),
      },
    })
  return {
      "documentoValido": True,
      "etiquetas": [detection["label"] for detection in detections],
      "recortes": crops,
  }


@document_guide_bp.route('/sessions', methods=['POST'])
@token_required
def create_guide_session():
  data = request.get_json(silent=True) or {}
  country = str(data.get("country") or "").upper()
  document_type = data.get("documentType")
  side = str(data.get("side") or "").lower()

  try:
    width = int(data.get("width") or 0)
    height = int(data.get("height") or 0)
  except (TypeError, ValueError):
    width = height = 0

  if not country or not get_guide_profile(country, document_type, side):
    return _error("Este documento no tiene guía disponible.", 422, "document_guide_unavailable")
  if width <= 0 or height <= 0:
    return _error("Las dimensiones de la cámara no son válidas.", 400, "invalid_frame_size")

  country_config = document_detection.documentDetection.get(country)
  if not country_config or not country_config.get("hasModel"):
    return _error("No hay modelo de detección para el país.", 422, "document_guide_unavailable")

  model_path = country_config.get("modelPath", "")
  try:
    session_id, token, expires_at = issue_guide_token(
        _guide_secret(),
        country=country,
        document_type=document_type,
        side=side,
        model_version=os.path.basename(model_path),
        ttl=GUIDE_SESSION_TTL_SECONDS,
    )
  except GuideTokenError:
    return _error("La guía no está configurada en el servidor.", 503, "guide_not_configured")

  return jsonify({
      "protocolVersion": PROTOCOL_VERSION,
      "sessionId": session_id,
      "guideToken": token,
      "expiresAt": expires_at,
      "target": GUIDE_TARGET_RECT,
      "stableMs": GUIDE_STABLE_MS,
      "frame": {
          "maxLongEdge": MAX_LONG_EDGE,
          "minLongEdge": MIN_LONG_EDGE,
          "maxBytes": MAX_FRAME_BYTES,
          "quality": 0.65,
      },
      "capture": {
          "maxConsecutiveRejections": 3,
          "cooldownMs": 400,
      },
      "modelVersion": os.path.basename(model_path),
  }), 201


@document_guide_bp.route('/sessions/<session_id>/frames', methods=['POST'])
@token_required
def process_guide_frame(session_id):
  token = request.form.get("guideToken")
  try:
    claims = _claims(session_id, token)
  except GuideTokenError as error:
    return _token_error(error)

  try:
    image = _read_uploaded_image("image", MAX_FRAME_BYTES)
  except ValueError as error:
    code = str(error)
    status = 413 if code == "image_too_large" else 400
    return _error("El frame no es válido.", status, code)

  try:
    labels = _load_yolo_labels(claims["country"])
  except Exception:
    return _error("No se pudieron cargar las etiquetas del modelo.", 500, "model_labels_unavailable")

  try:
    detections = _run_detection(
        image, labels, claims["country"], wait_timeout=GUIDE_MODEL_WAIT_SECONDS
    )
  except GuideInferenceBusy:
    return _error(
        "El detector está ocupado. Intenta de nuevo.",
        503,
        "guide_model_busy",
        headers={"Retry-After": "1"},
    )

  normalized = [detection["normalized"] for detection in detections]

  state = evaluate_guide(
      claims["country"],
      claims["doc"],
      claims["side"],
      normalized,
      compute_frame_quality(image),
      target=target_from_claims(claims),
  )
  stable_since, can_capture = update_stability(claims, state["code"])
  next_token = renew_guide_token(claims, _guide_secret(), stable_since)

  try:
    frame_id = int(request.form.get("frameId") or 0)
  except (TypeError, ValueError):
    frame_id = 0

  return jsonify({
      "sessionId": session_id,
      "frameId": frame_id,
      "code": state["code"],
      "canCapture": can_capture,
      "documentBox": state["documentBox"],
      "containerBoxes": state["containerBoxes"],
      "fit": state["fit"],
      "guideToken": next_token,
      "stableMs": GUIDE_STABLE_MS,
  }), 200


@document_guide_bp.route('/sessions/<session_id>/capture', methods=['POST'])
@token_required
def validate_guide_capture(session_id):
  token = request.form.get("guideToken")
  try:
    claims = _claims(session_id, token)
  except GuideTokenError as error:
    return _token_error(error)

  try:
    image = _read_uploaded_image("image", MAX_CAPTURE_BYTES)
  except ValueError as error:
    code = str(error)
    status = 413 if code == "image_too_large" else 400
    return _error("La captura no es válida.", status, code)

  try:
    labels = _load_yolo_labels(claims["country"])
  except Exception:
    return _error("No se pudieron cargar las etiquetas del modelo.", 500, "model_labels_unavailable")

  try:
    detections = _run_detection(
        image, labels, claims["country"], wait_timeout=GUIDE_MODEL_WAIT_SECONDS
    )
  except GuideInferenceBusy:
    return _error(
        "El detector está ocupado. Intenta de nuevo.",
        503,
        "guide_model_busy",
        headers={"Retry-After": "1"},
    )

  normalized = [detection["normalized"] for detection in detections]

  state = evaluate_guide(
      claims["country"],
      claims["doc"],
      claims["side"],
      normalized,
      compute_frame_quality(image),
      target=target_from_claims(claims),
  )
  stable_since = claims.get("stableSince")
  elapsed_since_stable = time.time() - float(stable_since) if stable_since is not None else -1

  if state["code"] == "ready" and elapsed_since_stable >= (GUIDE_STABLE_MS / 1000.0):
    return jsonify({
        "accepted": True,
        "detection": _build_detection_payload(detections),
    }), 200

  reason = state["code"] if state["code"] != "ready" else "not_stable"
  rejected_token = renew_guide_token(claims, _guide_secret(), None)
  return jsonify({
      "accepted": False,
      "reason": reason,
      "code": state["code"],
      "fit": state["fit"],
      "documentBox": state["documentBox"],
      "guideToken": rejected_token,
  }), 200
