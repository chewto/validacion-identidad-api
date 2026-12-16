# OJO con el WebSocket de progreso (utilities/ws_server.py):
# el servidor WS vive dentro del proceso Flask, así que sólo es correcto con UN
# worker (`WS_ENABLED=1` explícito). Con varios workers, el estado de
# suscripciones no se comparte: un mensaje emitido en otro worker se pierde y
# sólo uno puede tomar el puerto. Por eso, con `WS_ENABLED` sin definir (auto),
# el WS queda deshabilitado bajo gunicorn y el frontend usa `GET /progress`.
#
# Con OCR local (PaddleOCR) en el mismo proceso:
# - `eventlet` no es buena opción: la inferencia es CPU-bound y bloquea el hub
#   de greenlets. Se usa `gthread` para que cada petición corra en un hilo real.
# - El predictor de Paddle no debe usarse desde el hilo de una petición: cada
#   worker lo crea y usa solo en el carril OCR dedicado de `ocr_engine.py`.
# - Cada worker carga su propia copia del modelo OCR. 2 workers es el default;
#   si la RAM del servidor es limitada, bajar a 1 worker.
# - `timeout` se sube porque la primera inferencia puede tardar en cargar el
#   modelo y porque el flujo de reconocimiento facial ya es pesado.
workers = 2
worker_class = 'gthread'
threads = 4
worker_connections = 2000  # Maximum concurrent connections per worker
timeout = 300
graceful_timeout = 30
keepalive = 2

# Con OCR cargado en cada worker, reciclar workers recarga el modelo. Subir el
# límite (o ponerlo en 0) evita picos de latencia; monitorear memoria.
max_requests = 5000
max_requests_jitter = 50

...
accesslog = "/Logs/ekyc/gunicorn_access.log"  # Log HTTP requests to a file
errorlog = "/Logs/ekyc/gunicorn_error.log"  # Log errors to a file
loglevel = "info"  # Set log verbosity (debug, info, warning, error, critical)


# workers = 3
bind = "0.0.0.0:4000"
