"""Motor OCR local basado en PaddleOCR.

Reemplaza al microservicio ``validacion-ocr-back``: expone las mismas
operaciones (texto completo, OCR por etiqueta YOLO y deteccion de angulo)
pero ejecutandose dentro de este mismo proceso/aplicativo.

Decisiones de diseno:

- ``paddleocr`` **no** se importa al cargar este modulo. La carga es perezosa
  para que el arranque de Flask, los tests y los endpoints que no usan OCR no
  paguen el costo (ni el riesgo de incompatibilidad) de inicializar Paddle.
- El predictor de Paddle no es seguro para uso concurrente y tampoco debe
  crearse en una hebra para usarse en otra. Cada proceso tiene un carril con un
  unico hilo propio donde se construye el motor, se infiere, se convierte el
  resultado y se libera; las hebras de Gunicorn solo encolan y esperan.
- El preprocesamiento replica exactamente el del microservicio
  (``microservice-ocr/utility.py``) para que la salida sea equivalente.
- ``extract_by_labels`` acepta tanto el contrato del microservicio
  (``[{"label", "crop": [[y1, y2], [x1, x2]]}]``) como el de
  ``POST /document/detection?all=true``
  (``{"recortes": [{"etiqueta", "recorte": {...}}]}``).
"""

from __future__ import annotations

import os
import queue
import threading
import time
from concurrent.futures import Future, TimeoutError as FutureTimeoutError
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

import cv2
import numpy as np


class OcrEngineError(RuntimeError):
    """Error controlado del motor OCR (imagen invalida, modelo no disponible)."""


_JOB_TIMEOUT_DEFAULT = 280.0
_lane_lock = threading.Lock()
_lane_state = None
# Tras un fork el motor heredado no debe destruirse en el hilo de la peticion.
_retired_lane_states: List[_LaneState] = []


def _as_bool(value: Optional[str], default: bool) -> bool:
    if value is None or not str(value).strip():
        return default
    return str(value).strip().lower() in ("1", "true", "yes", "si", "sí", "on")


def enabled() -> bool:
    """Indica si el OCR local esta habilitado (``OCR_LOCAL_ENABLED``)."""
    return _as_bool(os.getenv("OCR_LOCAL_ENABLED"), True)


def _trace(event: str, **fields: Any) -> None:
    """Log de diagnostico opt-in (``OCR_TRACE=1``) al errorlog del worker."""
    if not _as_bool(os.getenv("OCR_TRACE"), False):
        return
    detalle = " ".join(f"{clave}={valor}" for clave, valor in fields.items())
    print(
        f"[ocr_engine] pid={os.getpid()} thread={threading.get_ident()} "
        f"event={event} {detalle}".rstrip(),
        flush=True,
    )


def _job_timeout() -> float:
    """Segundos maximos que una peticion espera al carril OCR."""
    raw = (os.getenv("OCR_JOB_TIMEOUT") or "").strip()
    if raw:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if value > 0:
            return value
    return _JOB_TIMEOUT_DEFAULT


class _LaneState:
    """Hilo unico donde viven el motor Paddle y todas sus operaciones nativas."""

    def __init__(self, pid: int):
        self.pid = pid
        self.engine = None
        self.queue: "queue.Queue[Tuple[Future, str, Any, Tuple[Any, ...]]]" = (
            queue.Queue()
        )
        self.thread = threading.Thread(
            target=self._run,
            name="ocr-engine",
            daemon=True,
        )

    def _run(self) -> None:
        while True:
            future, operation, fn, args = self.queue.get()
            _trace("job_start", op=operation)
            started = time.perf_counter()
            try:
                result = fn(*args)
            except BaseException as exc:
                future.set_exception(exc)
                _trace(
                    "job_end",
                    op=operation,
                    ok=False,
                    error=type(exc).__name__,
                    duration_ms=round((time.perf_counter() - started) * 1000, 1),
                )
            else:
                future.set_result(result)
                _trace(
                    "job_end",
                    op=operation,
                    ok=True,
                    duration_ms=round((time.perf_counter() - started) * 1000, 1),
                )


def _get_lane_state(create: bool = False) -> Optional[_LaneState]:
    """Devuelve el carril del proceso actual, recreandolo si hubo un fork."""
    global _lane_state

    pid = os.getpid()
    with _lane_lock:
        state = _lane_state
        if state is not None and state.pid == pid and state.thread.is_alive():
            return state

        if not create:
            return None

        if state is not None:
            _retired_lane_states.append(state)
        state = _LaneState(pid)
        _lane_state = state
        state.thread.start()
        _trace("lane_started", pid=pid)
        return state


def _submit(operation: str, fn: Any, *args: Any) -> Any:
    """Ejecuta ``fn`` en el carril OCR y espera su resultado.

    Si ya estamos en el hilo del carril se ejecuta directamente para permitir
    operaciones internas sin encolarse a si mismas.
    """
    state = _get_lane_state(create=True)
    if threading.current_thread() is state.thread:
        return fn(*args)

    future: Future = Future()
    state.queue.put((future, operation, fn, args))
    timeout = _job_timeout()
    try:
        return future.result(timeout=timeout)
    except FutureTimeoutError as exc:
        raise OcrEngineError(
            f"La operacion OCR '{operation}' excedio {timeout:.1f}s de espera."
        ) from exc


def _build_engine():
    """Construye el pipeline de PaddleOCR con la configuracion del microservicio.

    ``PADDLE_PDX_CACHE_HOME`` se fija antes de importar ``paddlex`` porque la
    cache se lee al importar ese paquete. En Docker ya viene definida por ENV;
    en desarrollo permite apuntar a un directorio distinto.

    Solo debe invocarse desde el hilo del carril OCR.
    """
    cache_home = os.getenv("PADDLE_PDX_CACHE_HOME")
    if cache_home:
        os.environ["PADDLE_PDX_CACHE_HOME"] = cache_home

    # Evitar segfaults (SIGSEGV / code 139) en Linux por oneDNN/MKL-DNN y
    # contencion de hilos OpenMP entre Paddle, PyTorch y OpenCV.
    enable_mkldnn = _as_bool(os.getenv("OCR_ENABLE_MKLDNN"), False)
    if not enable_mkldnn:
        os.environ.setdefault("FLAGS_use_mkldnn", "0")

    cpu_threads_raw = (os.getenv("OCR_CPU_THREADS") or "2").strip()
    try:
        cpu_threads = max(1, int(cpu_threads_raw))
    except ValueError:
        cpu_threads = 2

    # Import local a proposito: no cargar Paddle al importar este modulo.
    from paddleocr import PaddleOCR

    lang = (os.getenv("OCR_LANG") or "es").strip() or "es"
    return PaddleOCR(
        use_textline_orientation=True,
        lang=lang,
        enable_mkldnn=enable_mkldnn,
        cpu_threads=cpu_threads,
    )


def _lane_engine(state: Optional[_LaneState] = None):
    """Crea/retorna el motor, siempre dentro del hilo del carril OCR."""
    if state is None:
        state = _get_lane_state(create=False)

    if state is None or threading.current_thread() is not state.thread:
        raise OcrEngineError("El predictor OCR solo puede usarse desde el carril OCR.")

    if not enabled():
        raise OcrEngineError("El OCR local esta deshabilitado (OCR_LOCAL_ENABLED=0).")

    if state.engine is None:
        _trace("engine_build_start")
        try:
            state.engine = _build_engine()
        except Exception as exc:  # pragma: no cover - depende del entorno
            _trace("engine_build_error", error=type(exc).__name__)
            raise OcrEngineError(
                f"No se pudo inicializar PaddleOCR: {exc}"
            ) from exc
        _trace("engine_build_end")

    return state.engine


def get_engine():
    """Devuelve el pipeline de PaddleOCR, construyendolo la primera vez.

    Es una funcion interna del carril: llamarla desde una hebra de peticion
    reintroduciria el problema de afinidad de hilo.
    """
    return _lane_engine()


def _reset_engine_job() -> None:
    state = _get_lane_state(create=False)
    if state is None or threading.current_thread() is not state.thread:
        raise OcrEngineError("El motor OCR solo puede liberarse desde el carril OCR.")
    state.engine = None
    _trace("engine_reset")


def reset_engine() -> None:
    """Libera la instancia (util en tests y para forzar recarga)."""
    state = _get_lane_state(create=False)
    if state is None:
        return
    if threading.current_thread() is state.thread:
        _reset_engine_job()
        return
    _submit("reset_engine", _reset_engine_job)


def _paddleocr_disponible() -> bool:
    """Indica si el paquete ``paddleocr`` esta instalado (sin importarlo)."""
    try:
        import importlib.util

        return importlib.util.find_spec("paddleocr") is not None
    except Exception:
        return False


def status() -> Dict[str, Any]:
    """Estado del motor para diagnostico (no fuerza la carga)."""
    state = _get_lane_state(create=False)
    return {
        "enabled": enabled(),
        "paddleocrInstalled": _paddleocr_disponible(),
        "loaded": state is not None and state.engine is not None,
        "lang": (os.getenv("OCR_LANG") or "es").strip() or "es",
        "cacheHome": os.getenv("PADDLE_PDX_CACHE_HOME"),
        "modelSource": os.getenv("PADDLE_PDX_MODEL_SOURCE"),
        "jobTimeoutSeconds": _job_timeout(),
        "lane": {
            "started": state is not None,
            "alive": state is not None and state.thread.is_alive(),
            "pid": state.pid if state is not None else None,
            "pending": state.queue.qsize() if state is not None else 0,
        },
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
    """Inferencia sobre el predictor del carril OCR.

    Debe ejecutarse en el hilo que creo el motor. No se expone a las hebras de
    peticion: ``_submit`` es el unico punto de entrada.
    """
    state = _get_lane_state(create=False)
    if state is None or threading.current_thread() is not state.thread:
        raise OcrEngineError("La inferencia OCR solo puede ejecutarse en el carril OCR.")

    engine = _lane_engine(state)
    _trace("predict_start", shape=getattr(proc, "shape", None))
    started = time.perf_counter()
    try:
        result = engine.predict(proc)
    except Exception as exc:  # pragma: no cover - depende del runtime
        _trace(
            "predict_end",
            ok=False,
            error=type(exc).__name__,
            duration_ms=round((time.perf_counter() - started) * 1000, 1),
        )
        raise OcrEngineError(f"Fallo la inferencia de PaddleOCR: {exc}") from exc

    _trace(
        "predict_end",
        ok=True,
        duration_ms=round((time.perf_counter() - started) * 1000, 1),
    )
    return result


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


def _box_from_item(raw_box: Any) -> Optional[Tuple[int, int, int, int]]:
    """Convierte una caja (x1, y1, x2, y2) o poligono de 4 puntos en (x1, y1, x2, y2)."""
    if raw_box is None:
        return None
    arr = np.asarray(raw_box)
    if arr.ndim == 1 and arr.size == 4:
        x1, y1, x2, y2 = [int(round(float(v))) for v in arr]
        return (x1, y1, x2, y2)
    if arr.ndim == 2 and arr.shape[0] >= 2 and arr.shape[1] >= 2:
        xs = arr[:, 0]
        ys = arr[:, 1]
        return (int(round(float(xs.min()))), int(round(float(ys.min()))), int(round(float(xs.max()))), int(round(float(ys.max()))))
    return None


def _parse_result_with_boxes(result: Iterable[Any]) -> Tuple[List[str], List[Tuple[int, int, int, int]], int]:
    """Extrae textos, bounding boxes (x1, y1, x2, y2) y angulo de ``PaddleOCR.predict``."""
    texts: List[str] = []
    boxes: List[Tuple[int, int, int, int]] = []
    angle = 0

    for data in result or []:
        if not hasattr(data, "get"):
            continue

        pre = data.get("doc_preprocessor_res")
        if isinstance(pre, dict) and "angle" in pre:
            try:
                angle = int(pre["angle"])
            except (TypeError, ValueError):
                angle = 0

        raw_texts = data.get("rec_texts") or []
        raw_boxes = data.get("rec_boxes")
        if raw_boxes is None:
            raw_boxes = data.get("dt_polys")
        if raw_boxes is None:
            raw_boxes = data.get("rec_polys") or []

        for idx, raw_text in enumerate(raw_texts):
            text = str(raw_text).strip()
            if not text:
                continue
            box = _box_from_item(raw_boxes[idx]) if idx < len(raw_boxes) else None
            if box is None:
                continue
            texts.append(text)
            boxes.append(box)

    return texts, boxes, angle


def _predict_text_job(proc: np.ndarray) -> Tuple[List[str], int, bool, bool]:
    """Predice y convierte el resultado dentro del carril OCR."""
    return _parse_result(_predict(proc))


def _predict_boxes_job(proc: np.ndarray) -> Tuple[List[str], List[Tuple[int, int, int, int]], int]:
    """Predice y convierte palabras/cajas dentro del carril OCR."""
    return _parse_result_with_boxes(_predict(proc))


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
    texts, angle, _, _ = _submit("text", _predict_text_job, proc)
    return {"ocr": texts, "textAngle": angle}


def extract_text_with_boxes(img: np.ndarray, resolution: int = 1080) -> Dict[str, Any]:
    """OCR de la imagen completa devolviendo palabras y bounding boxes para LayoutLMv3."""
    proc = preprocessing(_validar_imagen(img), resolution, "")
    words, boxes, angle = _submit("text_boxes", _predict_boxes_job, proc)
    return {
        "words": words,
        "boxes": boxes,
        "imageSize": (int(proc.shape[1]), int(proc.shape[0])),
        "textAngle": angle,
    }


def extract_rotate(img: np.ndarray) -> Dict[str, Any]:
    """Contrato equivalente a ``POST {ocr_url}/rotate`` (texto + angulo)."""
    proc = preprocessing(img, 150, "sharp")
    texts, angle, _, _ = _submit("rotate", _predict_text_job, proc)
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

        texts, angle, has_angle, has_texts = _submit(
            f"yolo:{label}", _predict_text_job, crop_image
        )

        data: Dict[str, Any] = {"label": label, "coords": {"y": y, "x": x}}
        if has_angle:
            data["angle"] = angle
        if has_texts:
            data["text"] = texts

        extraidos.append(data)

    return extraidos
