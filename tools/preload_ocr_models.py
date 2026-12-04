"""Precarga los modelos de PaddleOCR durante el build de Docker.

En runtime el contenedor debe poder arrancar sin red: este script ejecuta una
inferencia minima para que PaddleX descargue y deje cacheados todos los
submodelos del pipeline OCR (deteccion, reconocimiento, orientacion de
documento, UVDoc y orientacion de linea).

Uso:
    PADDLE_PDX_CACHE_HOME=/opt/paddlex-cache python tools/preload_ocr_models.py

Si la descarga falla, el script termina con codigo != 0 para que el build de
Docker falle en vez de producir una imagen que falla en la primera peticion.
"""

from __future__ import annotations

import os
import sys

# Permite ejecutar `python tools/preload_ocr_models.py` desde la raiz del repo
# o desde la imagen Docker (/usr/src/app).
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)


def main() -> int:
    cache_home = os.getenv("PADDLE_PDX_CACHE_HOME")
    if not cache_home:
        print("[preload-ocr] PADDLE_PDX_CACHE_HOME no esta definida; se usara ~/.paddlex")

    try:
        import ocr_engine

        print(f"[preload-ocr] cache={ocr_engine.status()['cacheHome']!r} "
              f"lang={ocr_engine.status()['lang']!r}")

        resultado = ocr_engine.warmup()
        print(f"[preload-ocr] OCR de prueba OK: {resultado}")
    except Exception as exc:
        print(f"[preload-ocr] ERROR: no se pudieron precargar los modelos: {exc}")
        return 1

    print("[preload-ocr] modelos cacheados correctamente")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
