"""Diagnostico de crashes nativos del OCR local (SIGSEGV / code 139).

Cada escenario se ejecuta en un subproceso propio: si Paddle o alguna otra
libreria nativa tumba el proceso, el diagnostico sigue vivo y reporta el codigo
de salida. No importa ``paddleocr`` en el proceso padre.

Uso desde el contenedor de desarrollo (con los modelos ya precargados):

    python tools/diagnose_ocr_crash.py --image videos/test.jpg
    python tools/diagnose_ocr_crash.py --scenario two-threads --iterations 5

Escenarios:
    same-thread    Paddle solo, siempre en el hilo principal.
    two-threads    El motor se crea en un hilo y se vuelve a usar desde otros.
    concurrent     Cuatro hebras llaman a la vez, como en Gunicorn gthread.
    frameworks     Se cargan TensorFlow/PyTorch/ONNX (reconocimiento facial y
                   deteccion) antes de inicializar Paddle y ejecutar OCR.

El script es de diagnostico: no debe usarse como test de CI por defecto.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_IMAGE = ROOT / "videos" / "test.jpg"
SCENARIOS = ("same-thread", "two-threads", "concurrent", "frameworks")


def _load_image(path: str):
    import cv2

    image = cv2.imread(path)
    if image is None:
        raise RuntimeError(f"No se pudo decodificar la imagen: {path}")
    return image


def _call_ocr(image) -> dict:
    import ocr_engine

    return ocr_engine.extract_text(image)


def _scenario_same_thread(image, iterations: int) -> None:
    for index in range(iterations):
        result = _call_ocr(image)
        print(f"same-thread {index + 1}/{iterations}: {len(result.get('ocr', []))} lineas")


def _run_in_new_thread(image):
    result = {}
    error = {}

    def target():
        try:
            result["value"] = _call_ocr(image)
        except BaseException as exc:  # se reporta en el hilo principal
            error["exc"] = exc

    thread = threading.Thread(target=target, name="ocr-diagnostic", daemon=True)
    thread.start()
    thread.join()
    if "exc" in error:
        raise error["exc"]
    return result["value"]


def _scenario_two_threads(image, iterations: int) -> None:
    total = max(2, iterations)
    for index in range(total):
        result = _run_in_new_thread(image)
        print(
            f"two-threads {index + 1}/{total} (caller-{index}): "
            f"{len(result.get('ocr', []))} lineas"
        )


def _scenario_concurrent(image, iterations: int) -> None:
    total = max(4, iterations)
    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="ocr-caller") as pool:
        results = list(pool.map(lambda _index: _call_ocr(image), range(total)))
    print(f"concurrent: {len(results)}/{total} respuestas")


def _scenario_frameworks(image, iterations: int) -> None:
    # Mismo orden que un worker de la app: primero se cargan los modelos de
    # reconocimiento/deteccion y despues se inicializa Paddle.
    import reconocimiento  # noqa: F401  (DeepFace / TensorFlow / InsightFace)
    import document_detection  # noqa: F401  (Ultralytics / PyTorch / ONNX)

    for index in range(iterations):
        result = _call_ocr(image)
        print(
            f"frameworks {index + 1}/{iterations}: "
            f"{len(result.get('ocr', []))} lineas"
        )


def _run_child(args: argparse.Namespace) -> int:
    sys.path.insert(0, str(ROOT))
    try:
        image = _load_image(args.image)
        if args.scenario == "same-thread":
            _scenario_same_thread(image, args.iterations)
        elif args.scenario == "two-threads":
            _scenario_two_threads(image, args.iterations)
        elif args.scenario == "concurrent":
            _scenario_concurrent(image, args.iterations)
        elif args.scenario == "frameworks":
            _scenario_frameworks(image, args.iterations)
        else:
            raise ValueError(f"Escenario desconocido: {args.scenario}")
    except BaseException:
        traceback.print_exc()
        return 1
    return 0


def _crash_kind(code: int | None) -> str:
    if code is None:
        return "TIMEOUT"
    if code in (-11, 139):
        return "SIGSEGV"
    if code in (3221225477, -1073741819):
        return "ACCESS_VIOLATION"
    if code < 0:
        return f"senal {-code}"
    return "OK" if code == 0 else "ERROR"


def _run_parent(args: argparse.Namespace) -> int:
    selected = SCENARIOS if args.scenario == "all" else (args.scenario,)
    failed = False
    cmd_base = [
        sys.executable,
        str(Path(__file__).resolve()),
        "--child",
        "--image",
        args.image,
    ]

    for scenario in selected:
        cmd = cmd_base + [
            "--scenario",
            scenario,
            "--iterations",
            str(args.iterations),
        ]
        print(f"\n=== {scenario} ===", flush=True)
        started = time.perf_counter()
        try:
            process = subprocess.run(
                cmd,
                cwd=str(ROOT),
                text=True,
                capture_output=True,
                timeout=args.timeout,
            )
            code = process.returncode
            output = (process.stdout or "") + (process.stderr or "")
            kind = _crash_kind(code)
        except subprocess.TimeoutExpired as exc:
            code = None
            output = str(exc.stdout or "") + str(exc.stderr or "")
            kind = "TIMEOUT"

        elapsed = time.perf_counter() - started
        print(f"resultado: {kind} (returncode={code}, {elapsed:.1f}s)", flush=True)
        lines = [line for line in output.splitlines() if line.strip()]
        for line in lines[-15:]:
            print(f"  {line}")
        if code != 0 or kind != "OK":
            failed = True

    return 1 if failed else 0


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--scenario",
        choices=("all",) + SCENARIOS,
        default="all",
        help="Escenario a ejecutar (por defecto todos).",
    )
    parser.add_argument(
        "--image",
        default=str(DEFAULT_IMAGE),
        help="Imagen de prueba (por defecto videos/test.jpg).",
    )
    parser.add_argument(
        "--iterations",
        type=int,
        default=3,
        help="Inferencias por escenario.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=900.0,
        help="Segundos maximos por escenario.",
    )
    parser.add_argument("--child", action="store_true", help=argparse.SUPPRESS)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    args.image = os.path.abspath(args.image)
    if args.child:
        return _run_child(args)
    if not os.path.isfile(args.image):
        print(f"No existe la imagen: {args.image}", file=sys.stderr)
        return 2
    if args.iterations < 1:
        print("--iterations debe ser al menos 1", file=sys.stderr)
        return 2
    return _run_parent(args)


if __name__ == "__main__":
    raise SystemExit(main())
