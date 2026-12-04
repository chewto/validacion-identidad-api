"""Motor OCR local basado en PaddleOCR.

Reemplaza al microservicio ``validacion-ocr-back``: expone las mismas
operaciones (texto completo, OCR por etiqueta YOLO y deteccion de angulo)
pero ejecutandose dentro de este mismo proceso/aplicativo.

Decisiones de diseno:

- ``paddleocr`` **no** se importa al cargar este modulo. La carga es perezosa
  para que el arranque de Flask, los tests y los endpoints que no usan OCR no
  paguen el costo (ni el riesgo de incompatibilidad) de inicializar Paddle.
- El predictor de Paddle no es seguro para uso concurrente: toda inferencia
  pasa por ``_predict_lock``.
- El preprocesamiento replica exactamente el del microservicio
  (``microservice-ocr/utility.py``) para que la salida sea equivalente.
- ``extract_by_labels`` acepta tanto el contrato del microservicio
  (``[{"label", "crop": [[y1, y2], [x1, x2]]}]``) como el de
  ``POST /document/detection?all=true``
  (``{"recortes": [{"etiqueta", "recorte": {...}}]}``).
"""

from __future__ import annotations

import os
import threading
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

import cv2
import numpy as np


class OcrEngineError(RuntimeError):
    """Error controlado del motor OCR (imagen invalida, modelo no disponible)."""


_engine = None
_engine_lock = threading.Lock()
_predict_lock = threading.Lock()


def _as_bool(value: Optional[str], default: bool) -> bool:
    if value is None or not str(value).strip():
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "si", "sí", "on")


def enabled() -> bool:
    """Indica si el OCR local esta habilitado (``OCR_LOCAL_ENABLED``)."""
    return _as_bool(os.getenv("OCR_LOCAL_ENABLED"), True)


def _build_engine():
    """Construye el pipeline de PaddleOCR con la configuracion del microservicio.

    ``PADDLE_PDX_CACHE_HOME`` se fija antes de importar ``paddlex`` porque la
    cache se lee al importar ese paquete. En Docker ya viene definida por ENV;
    en desarrollo permite apuntar a un directorio distinto.
    """
    cache_home = os.getenv("PADDLE_PDX_CACHE_HOME")
    if cache_home:
        os.environ["PADDLE_PDX_CACHE_HOME"] = cache_home

    # Import local a proposito: no cargar Paddle al importar este modulo.
    from paddleocr import PaddleOCR

    lang = (os.getenv("OCR_LANG") or "es").strip() or "es"
    return PaddleOCR(use_textline_orientation=True, lang=lang)


def get_engine():
    """Devuelve el pipeline de PaddleOCR, construyendolo la primera vez."""
    global _engine

    if not enabled():
        raise OcrEngineError("El OCR local esta deshabilitado (OCR_LOCAL_ENABLED=0).")

    if _engine is None:
        with _engine_lock:
            if _engine is None:
                try:
                    _engine = _build_engine()
                except Exception as exc:  # pragma: no cover - depende del entorno
                    raise OcrEngineError(
                        f"No se pudo inicializar PaddleOCR: {exc}"
                    ) from exc

    return _engine


def reset_engine() -> None:
    """Libera la instancia (util en tests y para forzar recarga)."""
    global _engine
    with _engine_lock:
        _engine = None


def _paddleocr_disponible() -> bool:
    """Indica si el paquete ``paddleocr`` esta instalado (sin importarlo)."""
    try:
        import importlib.util

        return importlib.util.find_spec("paddleocr") is not None
    except Exception:
        return False


def status() -> Dict[str, Any]:
    """Estado del motor para diagnostico (no fuerza la carga)."""
    return {
        "enabled": enabled(),
        "paddleocrInstalled": _paddleocr_disponible(),
        "loaded": _engine is not None,
        "lang": (os.getenv("OCR_LANG") or "es").strip() or "es",
        "cacheHome": os.getenv("PADDLE_PDX_CACHE_HOME"),
        "modelSource": os.getenv("PADDLE_PDX_MODEL_SOURCE"),
    }


def _validar_imagen(img: Any) -> np.ndarray:
    if img is None:
        raise OcrEngineError("La imagen es None.")

    if not isinstance(img, np.ndarray):
        try:
            img = np.asarray(img)
        except Exception as exc:
            raise OcrEngineError(f"La imagen no se pudo convertir a ndarray: {exc}") from exc

    if img.size == 0:
        raise OcrEngineError("La imagen esta vacia.")

    if img.ndim == 2:
        img = cv2.cvtColor(img, cv2.COLOR_GRAY2BGR)
    elif img.ndim != 3 or img.shape[2] not in (3, 4):
        raise OcrEngineError(f"Formato de imagen no soportado: shape={img.shape}")

    if img.ndim == 3 and img.shape[2] == 4:
        img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)

    return np.ascontiguousarray(img)


def preprocessing(img: np.ndarray, resolution: int, filters: str) -> np.ndarray:
    """Replica el preprocesamiento del microservicio OCR.

    - Reduce el ancho a ``resolution`` si la imagen es mas grande.
    - ``sharp``: kernel [[0,-1,0],[-1,5,-1],[0,-1,0]].
    - Otros filtros se conservan por compatibilidad aunque hoy no se usan.
    """
    img = _validar_imagen(img)

    h0, w0 = img.shape[:2]

    if resolution and resolution < w0:
        h1 = int(h0 * resolution / w0)
        img = cv2.resize(img, (resolution, h1), interpolation=cv2.INTER_AREA)

    proc = img.copy()

    if "gray" in filters:
        proc = cv2.cvtColor(proc, cv2.COLOR_BGR2GRAY)
    if "hist" in filters:
        gray = proc if proc.ndim == 2 else cv2.cvtColor(proc, cv2.COLOR_BGR2GRAY)
        proc = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(gray)
    if "sharp" in filters:
        kernel = np.array([[0, -1, 0], [-1, 5, -1], [0, -1, 0]])
        proc = cv2.filter2D(proc, -1, kernel)
    if "blur" in filters:
        proc = cv2.medianBlur(proc, 3)
    if "thresh" in filters:
        if proc.ndim == 2:
            _, proc = cv2.threshold(proc, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)

    if proc.ndim == 2:
        proc = cv2.cvtColor(proc, cv2.COLOR_GRAY2BGR)

    return np.ascontiguousarray(proc)


def _predict(proc: np.ndarray):
    """Inferencia serializada sobre el predictor compartido."""
    engine = get_engine()
    with _predict_lock:
        try:
            return engine.predict(proc)
        except Exception as exc:  # pragma: no cover - depende del runtime
            raise OcrEngineError(f"Fallo la inferencia de PaddleOCR: {exc}") from exc


def _parse_result(result: Iterable[Any]) -> Tuple[List[str], int, bool, bool]:
    """Extrae textos y angulo del resultado de ``PaddleOCR.predict``.

    Devuelve ``(texts, angle, has_angle, has_texts)``. ``has_*`` distingue
    "no vino el campo" de "vino vacio", para replicar el contrato del
    microservicio.
    """
    texts: List[str] = []
    angle = 0
    has_angle = False
    has_texts = False

    for data in result or []:
        if not hasattr(data, "get"):
            continue

        pre = data.get("doc_preprocessor_res")
        if isinstance(pre, dict) and "angle" in pre:
            try:
                angle = int(pre["angle"])
            except (TypeError, ValueError):
                angle = 0
            has_angle = True

        if "rec_texts" in data:
            has_texts = True
            raw_texts = data.get("rec_texts") or []
            try:
                texts = [str(t) for t in raw_texts]
            except TypeError:
                texts = [str(raw_texts)]

    return texts, angle, has_angle, has_texts


def warmup() -> Dict[str, Any]:
    """Construye el motor y ejecuta una inferencia minima.

    Se usa en el build de Docker (precarga de modelos) y en health checks
    manuales.
    """
    imagen = np.full((64, 256, 3), 255, dtype=np.uint8)
    return extract_text(imagen, resolution=256)


def extract_text(img: np.ndarray, resolution: int = 1080) -> Dict[str, Any]:
    """OCR de la imagen completa.

    Contrato equivalente a ``POST {ocr_url}/ocr``:
    ``{"ocr": [lineas], "textAngle": 0|90|180|270}``.
    """
    proc = preprocessing(img, resolution, "sharp")
    texts, angle, _, _ = _parse_result(_predict(proc))
    return {"ocr": texts, "textAngle": angle}


def extract_rotate(img: np.ndarray) -> Dict[str, Any]:
    """Contrato equivalente a ``POST {ocr_url}/rotate`` (texto + angulo)."""
    proc = preprocessing(img, 150, "sharp")
    texts, angle, _, _ = _parse_result(_predict(proc))
    return {"ocr": texts, "textAngle": angle}


def extract_angle(img: np.ndarray) -> int:
    """Solo el angulo de orientacion del documento."""
    return int(extract_rotate(img)["textAngle"])


def _normalizar_crop(crop: Any) -> Optional[List[List[int]]]:
    """Normaliza un crop ``[[y1, y2], [x1, x2]]`` a enteros."""
    if not isinstance(crop, (list, tuple)) or len(crop) < 2:
        return None

    try:
        (y1, y2), (x1, x2) = crop[0], crop[1]
        return [[int(y1), int(y2)], [int(x1), int(x2)]]
    except (TypeError, ValueError):
        return None


def _normalizar_recorte(recorte: Any) -> Optional[List[List[int]]]:
    """Convierte ``{"left","right","top","bottom"}`` a ``[[y1,y2],[x1,x2]]``."""
    if not isinstance(recorte, dict):
        return None

    try:
        top = int(recorte["top"])
        bottom = int(recorte["bottom"])
        left = int(recorte["left"])
        right = int(recorte["right"])
    except (KeyError, TypeError, ValueError):
        return None

    return [[top, bottom], [left, right]]


def _normalizar_labels(labels: Any) -> List[Dict[str, Any]]:
    """Acepta los contratos conocidos y devuelve ``[{"label", "crop"}]``."""
    if labels is None:
        return []

    if isinstance(labels, dict):
        labels = labels.get("recortes") or labels.get("labels") or []

    if not isinstance(labels, (list, tuple)):
        return []

    normalizados: List[Dict[str, Any]] = []

    for item in labels:
        if not isinstance(item, dict):
            continue

        label = item.get("label", item.get("etiqueta"))
        if label is None:
            continue

        crop = _normalizar_crop(item.get("crop"))
        if crop is None:
            crop = _normalizar_recorte(item.get("recorte"))
        if crop is None:
            continue

        normalizados.append({"label": str(label), "crop": crop})

    return normalizados


def _esta_excluida(label: str, no_ocr_labels: Union[str, Sequence[str], None]) -> bool:
    """Replica el ``not in`` del microservicio.

    Si ``no_ocr_labels`` es un string se usa contencion (substring), igual que
    el servicio original; si es una lista, pertenencia exacta.
    """
    if not no_ocr_labels:
        return False
    if isinstance(no_ocr_labels, str):
        return label in no_ocr_labels
    try:
        return label in set(no_ocr_labels)
    except TypeError:
        return False


def extract_by_labels(
    img: np.ndarray,
    labels: Any,
    no_ocr_labels: Union[str, Sequence[str], None] = "",
) -> List[Dict[str, Any]]:
    """OCR por region YOLO.

    Contrato equivalente a ``POST {ocr_url}/yolo-ocr``:
    ``[{"label", "coords": {"y": [...], "x": [...]}, "angle"?, "text"?}]``.
    """
    coords = _normalizar_labels(labels)
    if not coords:
        return []

    proc = preprocessing(img, 1080, "sharp")
    extraidos: List[Dict[str, Any]] = []

    for item in coords:
        label = item["label"]
        y, x = item["crop"]

        crop_image = proc[y[0]:y[1], x[0]:x[1]]
        if crop_image is None or crop_image.size == 0:
            print(
                f"[ocr_engine] ADVERTENCIA: recorte vacio para la etiqueta {label} "
                f"con coords Y:{y}, X:{x}"
            )
            continue

        if _esta_excluida(label, no_ocr_labels):
            continue

        texts, angle, has_angle, has_texts = _parse_result(_predict(crop_image))

        data: Dict[str, Any] = {"label": label, "coords": {"y": y, "x": x}}
        if has_angle:
            data["angle"] = angle
        if has_texts:
            data["text"] = texts

        extraidos.append(data)

    return extraidos
