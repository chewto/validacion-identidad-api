# validacion-identidad-api

Microservicio Flask de validacion de identidad (eKYC). Se conecta a una base
MariaDB `pki_validacion` en `identidad.efirmaplus.com` a traves de dos endpoints
separados por pais, ambos con **mTLS**.

| Origen    | Puerto | Variable      | Usuario             |
|-----------|--------|---------------|---------------------|
| COLOMBIA  | 3300   | `DB_COL_URI`  | `administrador_ssl` |
| HONDURAS  | 3310   | `DB_HON_URI`  | `administrador`     |

## Conexion TLS / mTLS

El formato de la variable de entorno es:

```
mysql://<user>:<pass>@<host>:<port>/<database>
  ?ssl=true
  &ssl_ca=/ssl/ca.pem
  &ssl_cert=/ssl/client-cert.pem
  &ssl_key=/ssl/client-key.pem
  &ssl_verify_cert=true
  &tls_version=TLSv1.2,TLSv1.3
```

`ssl=true` **no es opcional**. Sin el, el driver no exige TLS y negocia en
claro en silencio cuando algo falla. Si la password contiene `@ / ? #` hay que
percent-encodearla (`%40` `%2F` `%3F` `%23`); un `.env` mal escrito no tumba el
arranque, se reporta como error en tiempo de request.

### Montaje de los certificados

Los tres PEM viven en un directorio del host y se montan de **solo lectura**
dentro del contenedor. Nunca se copian al build context ni al `Dockerfile`:

```yaml
services:
  api:
    build: .
    ports:
      - "4000:4000"
    environment:
      DB_COL_URI: "mysql://...?ssl=true&ssl_ca=/ssl/ca.pem&..."
      DB_HON_URI: "mysql://...?ssl=true&ssl_ca=/ssl/ca.pem&..."
    volumes:
      - /ruta/real/del/host/ssl:/ssl:ro   # <- CA + certificado y clave de cliente
      - /ruta/real/del/host/logs:/Logs/ekyc
```

Dentro del contenedor se validan antes de abrir el socket: si un PEM falta, la
ruta es relativa, o el proceso no puede leerlo, la conexion falla con
`DbConnectionError` en espanol diciendo que archivo falta. **Nunca** degrada a
texto plano.

## Limitacion conocida: NO se verifica el hostname del servidor

`mariadb==1.1.12` (MariaDB Connector/Python sobre Connector/C 3.4.4) **no puede
validar el SAN/hostname** del certificado del servidor. No existe el flag
`ssl_verify_identity` en este driver. Lo unico que hace `ssl_verify_cert=true` es
verificar que la cadena de confianza sea valida contra `ssl_ca`.

Consecuencia: el cifrado esta garantizado y la CA esta verificada, pero **no se
puede probar que el servidor sea realmente `identidad.efirmaplus.com`**. Quien
herede este codigo debe saber que esa garantia falta.

Mitigaciones, en orden de preferencia:

1. **Firewall abierto solo por IP de origen del servidor**, nunca por rango.
   Es la unica que compensa de verdad el problema.
2. **`tls_version=TLSv1.2,TLSv1.3` pineado** en la URI, para que no se negocie
   una version vieja.
3. Este README, para que la limitacion no se pierda.

No hay parche casero de verificacion de hostname sobre el driver en C. Si
alguna vez hace falta esa garantia, la via es un proxy TLS (HAProxy, stunnel) o
migrar el driver.

## Diagnostico

`GET /db-status?country=COL` es el unico endpoint que expone el error real de
conexion; las demas rutas devuelven `()` / `{}` ante fallo, por diseno.

Dentro del contenedor:

```bash
ls -l /ssl/                          # los tres PEM, legibles por el usuario del proceso
openssl x509 -in /ssl/ca.pem -noout -subject -issuer -dates
openssl rsa  -in /ssl/client-key.pem -noout -check
openssl s_client -connect identidad.efirmaplus.com:3300 -starttls mysql -showcerts 2>/dev/null \
  | openssl x509 -noout -text | grep -A1 "Subject Alternative Name"
```

En el servidor MariaDB, `SHOW STATUS LIKE 'Ssl_%'` debe traer `ssl_cipher` no
vacio, y `ssl_type` debe incluir `CERTIFICATE` si el usuario exige `REQUIRE X509`
(mTLSAssertion).

## Respuesta de `/ocr/anverso` y `/ocr/reverso`

Ademas de `messages`, ambas rutas devuelven los datos que no coinciden con el
documento para que el frontend pueda mostrar un mensaje por campo:

```json
{
  "mismatches": [
    {
      "field": "name",
      "label": "nombre",
      "source": "ocr",
      "message": "Su nombre no coincide con los datos legibles del documento.",
      "percentage": 35,
      "threshold": 50
    }
  ],
  "hasMismatch": true
}
```

- `field`: `name`, `lastName` o `ID`.
- `source`: `ocr` o `mrz`.
- `threshold`: 50 para OCR y 51 para MRZ.
- `hasMismatch`: `true` si `mismatches` tiene al menos un dato discrepante.

`mismatches` siempre viene en la respuesta (`[]` si no hay discrepancias). Los
fallos de lectura se informan en `messages` como "No se pudo leer ..." y no se
cuentan como mismatch. En el reverso, la comparacion por MRZ solo se hace si el
tipo de documento tiene MRZ en ese lado y el MRZ extraido alcanza
`valid_score >= 51`; si el MRZ es opcional, el aviso se muestra igual pero
`validSide` conserva la regla actual. El frontend debe mostrar `mismatches` (o
`messages`) aunque `validSide` sea `true`.

## OCR local (PaddleOCR)

El OCR de los documentos corre en este mismo aplicativo (`ocr_engine.py`) y ya
no depende del microservicio `validacion-ocr-back`.

- `POST /ocr/text`, `POST /ocr/yolo-ocr`, `POST /ocr/rotate` y `GET /ocr/status`
  replican el contrato del microservicio y exigen token.
- `POST /ocr/anverso` y `POST /ocr/reverso` calculan `ocr` y `textAngle` si el
  cliente no los envía. Si los envía, se respetan (compatibilidad).
- `POST /validation/process-revalidation` ejecuta YOLO y OCR en proceso; ya no
  hace HTTP contra `/document/detection`, `/document/validate` ni `/rotate`.

### Dependencias

```bash
pip install -r requirements.txt
pip install --no-deps -r requirements-ocr.txt
```

`paddleocr==3.0.2` declara `paddlex[ie,multimodal,ocr]`, y el extra `ie`
arrastra langchain/openai. Este aplicativo solo necesita el pipeline OCR, por
eso `requirements.txt` instala `paddlex[ocr,multimodal]` y `paddleocr` se
instala sin dependencias. El `Dockerfile` hace los dos pasos.

Versiones clave (mismas que usaba el microservicio para mantener paridad):
`paddlepaddle==3.0.0`, `paddlex==3.0.2`, `opencv-*==4.10.0.84`,
`opt_einsum==3.3.0`, `huggingface-hub==0.33.0`, `numpy==2.1.3`,
`protobuf==5.29.5`.

### Variables de entorno

| Variable | Default | Descripción |
|---|---|---|
| `OCR_LOCAL_ENABLED` | `1` | `0` deshabilita el motor local. |
| `OCR_LANG` | `es` | Idioma de PaddleOCR. No cambiar sin probar paridad. |
| `OCR_TRACE` | `0` | `1` registra PID, hilo y duración de cada trabajo OCR en el errorlog. |
| `OCR_JOB_TIMEOUT` | `280` | Segundos máximos que una petición espera al carril OCR. |
| `PADDLE_PDX_CACHE_HOME` | `~/.paddlex` / `/opt/paddlex-cache` en Docker | Caché de modelos. Se lee al importar `paddlex`. |
| `PADDLE_PDX_MODEL_SOURCE` | `huggingface` | `bos` si HuggingFace no es accesible en build. |
| `VALIDATION_BASE_URL` | `http://desarrollo.e-custodia.com` | Base del único self-call que queda (`/validation/revalidacion`). |

### Modelos y build

El `Dockerfile` es multi-stage, instala `libgomp1` (Paddle) y `libgl1`
(OpenCV) y ejecuta `tools/preload_ocr_models.py` para hornear los modelos en
`/opt/paddlex-cache`. En runtime se define `HF_HUB_OFFLINE=1`: si falta un
modelo, el error debe verse en el build, no en la primera validación.

Si Paddle y TensorFlow/PyTorch no pudieran convivir en el mismo proceso, la
salida es aislar Paddle en un proceso/worker con la **misma imagen y venv**
(no volver a un microservicio separado). La decisión se toma con la prueba:

```bash
OCR_PARITY=1 python -m unittest tests.test_ocr_parity -v
```

Preflight del servidor: `paddlepaddle` 3.0.0 necesita CPU con AVX
(`lscpu | grep avx`) y `libgomp1` en la imagen. Sin AVX, Paddle no arranca.

### Gunicorn

Con OCR local se usa `worker_class = "gthread"` (la inferencia es CPU-bound y
bloquearía eventlet), `workers = 2`, `threads = 4`, `timeout = 300`. Cada
worker carga su propia copia del modelo: si la RAM es limitada, usar
`workers = 1`. Con un solo worker también queda habilitado el WebSocket de
progreso (ver más abajo).

### Estabilidad del OCR y crashes nativos

El predictor de Paddle no es seguro para uso concurrente y tampoco debe
crearse en una hebra para usarse desde otra (afinidad de hilo de oneDNN). Un
lock de inferencia no resuelve ese segundo caso. Por eso cada worker tiene un
carril con un único hilo propio: allí se construye el motor, se infiere, se
convierte el resultado y se libera. Las hebras de Gunicorn solo encolan el
trabajo y esperan; Gunicorn sigue usando `gthread` para atender las demás
peticiones.

`main.py` activa `faulthandler` en cada worker. Si una librería nativa produce
un `SIGSEGV` (Gunicorn lo reporta como `code 139`), el errorlog
(`/Logs/ekyc/gunicorn_error.log`) debe mostrar la pila Python de cada hebra.
Para correlacionar el fallo con el OCR, activar `OCR_TRACE=1` de forma temporal
en desarrollo.

El diagnóstico por escenarios se ejecuta dentro del contenedor con los modelos
ya precargados:

```bash
python tools/diagnose_ocr_crash.py --image videos/test.jpg
```

Cada escenario corre en un subproceso: Paddle solo en un hilo, uso desde otro
hilo, llamadas concurrentes y OCR después de cargar TensorFlow/PyTorch. Un
resultado `SIGSEGV` en `same-thread` apunta al motor o a la imagen del sistema;
en `frameworks` apunta a la convivencia de runtimes nativos y requiere aislar
Paddle en un proceso dedicado. La prueba de paridad real sigue siendo:

```bash
OCR_PARITY=1 python -m unittest tests.test_ocr_parity -v
```

Medición local de referencia (Windows, CPU, `videos/test.jpg`): la primera
inferencia tarda ~17 s porque incluye la carga del modelo; `yolo-ocr` sobre 14
etiquetas tarda ~39 s; el RSS del proceso sube ~730 MB. Medir estos números en
el servidor antes de fijar `workers`. El barrido de etiquetas es el costo
dominante: si se necesita bajar latencia, se puede pasar una lista de
`noOcrLabels` (FOTO, FIRMA, HUELLA, etc.) que no aportan texto, a costa de
guardar menos entradas en `ocr_yolo`.

### Ahorro de disco: torch CPU (default en Docker)

En Linux, `torch==2.7.1` instalado desde PyPI arrastra `nvidia-*` y `triton`
(varios GB) aunque la imagen no tenga GPU/CUDA. El `Dockerfile` instala por
defecto `torch==2.7.1+cpu` y `torchvision==0.22.1+cpu` desde
`https://download.pytorch.org/whl/cpu` usando un constraints temporal. Para
una imagen con GPU:

```bash
docker build --build-arg TORCH_CPU=0 ...
```

En desarrollo local (Windows) los wheels de PyPI ya son CPU; no hace falta
hacer nada. Si se quiere forzar en un venv:

```bash
pip install --index-url https://download.pytorch.org/whl/cpu \
    torch==2.7.1+cpu torchvision==0.22.1+cpu
```

`torch==2.7.1` en `requirements.txt` queda satisfecho por `2.7.1+cpu` (PEP
440), y `ultralytics`/`insightface` siguen funcionando en CPU. Verificar con
`pip freeze | grep torch` y una inferencia YOLO antes de desplegar.

## Modelos ONNX para navegador

Los modelos de deteccion de documentos (`colombia-v0.1.pt` y
`honduras-v0.1.pt`) se pueden exportar a ONNX autocontenido para inferencia en el
navegador con `onnxruntime-web` y publicarse como CDN en Hugging Face. La API
sigue usando los `.pt`; estos ONNX son artefactos derivados y no se versionan
(`models/onnx/` esta en `.gitignore` y `.dockerignore`).

```bash
python scripts/export_onnx.py     # genera models/onnx/*.onnx + metadata.json + README.md

# Variante INT8 de Colombia (~20 MB) para pruebas en el navegador:
python scripts/export_onnx.py --models models/colombia-v0.1.pt --int8 \
  --calib-dir ../entrenamiento/datasets/colombia/train/images

# Variante INT8 de Honduras (~29 MB); exclude-head + reduce-range mejora la fidelidad:
python scripts/export_onnx.py --models models/honduras-v0.1.pt --int8 \
  --exclude-head --reduce-range \
  --calib-dir ../dataset-maker/datasets/Honduras/DNI/images/train

python scripts/verify_onnx.py --report models/onnx/verification_report.json
python scripts/verify_onnx.py --only honduras-v0.1.onnx honduras-v0.1-int8.onnx \
  --images ../dataset-maker/datasets/Honduras/DNI/images/val \
  --report models/onnx/verification_report_honduras.json
```

El INT8 usa cuantizacion QDQ calibrada y mantiene la entrada/salida `float32`,
asi que el preprocesado del navegador no cambia. La verificacion INT8 exige
recall/precision >= 0.90, recall de clases contenedor >= 0.99 y una variacion
de confianza acotada frente a FP32. Colombia queda en ~0.93 de recall/precision
y Honduras en ~0.91/0.98; ambos conservan el 100 % de los contenedores.

Contrato de entrada/salida, ejemplo completo en JavaScript y comandos de
publicacion en [`docs/onnx-models.md`](docs/onnx-models.md).

## Guia de captura en tiempo real

El backend puede guiar la captura del documento sin que el navegador descargue
YOLO. Usa los modelos `.pt` de `models/` y las clases YOLO del pais. El modulo
`document_guide.py` contiene los perfiles, las reglas de encuadre/calidad y los
tokens firmados; `blueprints/document_guide_bp.py` expone las rutas.

- `POST /document/guide/sessions`: crea una sesion para `country`,
  `documentType`, `side`, `width` y `height`. Devuelve `guideToken`,
  `sessionId`, objetivo y limites.
- `POST /document/guide/sessions/<id>/frames`: recibe un JPEG reducido y el
  `guideToken`. Devuelve el codigo de guia, el encaje y un token renovado.
- `POST /document/guide/sessions/<id>/capture`: recibe la foto completa. Si
  pasa las mismas reglas sobre la imagen final devuelve `accepted: true` y la
  deteccion que usara el OCR; si no, un motivo y un token para reintentar.

La sesion no se guarda en un almacen compartido. Es un token firmado con una
clave derivada de `SECRET_KEY`, audiencia propia y expiracion fija (180 s). No
sirve como token de `Authorization`. El estado `stableSince` solo lo modifica
el servidor. La ausencia de almacenamiento compartido permite que la peticion
caiga en cualquiera de los workers de Gunicorn.

Para no saturar el mismo proceso que atiende OCR y validacion, cada modelo usa
un lock de inferencia. La guia espera como maximo 2 segundos y, si el modelo
esta ocupado, responde 503 con `Retry-After`. Los frames no se guardan ni se
registran; solo se procesan en memoria.

El frontend debe enviar `VITE_DOCUMENT_GUIDE_ENGINE=server`. El motor ONNX del
navegador se conserva en el repositorio, pero no se activa en ese modo.

## Pruebas

```bash
pytest tests/test_db_tls.py     # contrato de la conexion TLS
pytest tests/test_ocr_engine.py tests/test_ocr_fallback.py  # motor/rutas OCR local
pytest tests/test_document_guide.py                       # guia en tiempo real (detector simulado)
OCR_PARITY=1 pytest tests/test_ocr_parity.py                # requiere Paddle y videos/test.jpg
```

`tests/` esta en `.gitignore`, asi que la suite no viaja en el repo ni corre en
CI. Si tocás la conexion, corré estos tests antes de desplegar.

## Desarrollo

```bash
python main.py                  # desarrollo, puerto 4000
gunicorn -c gunicorn_config.py main:app
```

Timeouts de conexion configurables por variable de entorno, para no colgarse si
el firewall dropea el SYN en los puertos no estandar:

| Variable             | Default |
|----------------------|---------|
| `DB_CONNECT_TIMEOUT` | `10`    |
| `DB_READ_TIMEOUT`    | `30`    |
| `DB_WRITE_TIMEOUT`   | `30`    |

## Prueba de vida (`/anti-spoof`): frames configurables

`POST /anti-spoof` extrae frames del video con `getFrames()` (`reconocimiento.py`),
que toma **1 frame cada `interval_ms` milisegundos** (no usa un contador de frames).
En máquinas con poca CPU/RAM, leer y analizar menos frames reduce mucho el costo
(`faceDetection`, anti-spoofing con DeepFace y detección de documento).

| Variable                       | Default | Descripción |
|--------------------------------|---------|-------------|
| `ANTI_SPOOF_FRAME_INTERVAL_MS` | `333`   | Milisegundos entre frames muestreados (~3 fps). Mayor = menos frames leídos. Mínimo efectivo: `50`. |

Ejemplo para un servidor limitado (≈ 1 fps):

```bash
ANTI_SPOOF_FRAME_INTERVAL_MS=1000 python main.py
```

Notas:

- La variable se lee **al arrancar el proceso**; requiere reinicio para aplicarse.
- Valores vacíos, no numéricos o `<= 0` caen al default (`333`) con una advertencia;
  valores por debajo de `50` se elevan a `50`.
- La respuesta incluye `frameIntervalMs` y `framesCount` (frames realmente
  procesados) para verificar la configuración.
- Intervalos muy altos degradan la prueba de vida: con pocos frames
  `movementDetection` puede fallar ("No se pudo validar el movimiento facial").
  Rango recomendado: `333`–`2000`.
- Si el intervalo es tan alto (o el video tan corto) que no se extrae ningún frame,
  el endpoint responde `400 {"error": "No se pudieron extraer frames del video."}`.

## Progreso en tiempo real (WebSocket)

`utilities/ws_server.py` levanta un servidor WebSocket en un hilo daemon del
mismo proceso Flask y `notify_progress(...)` (usado por `blueprints/ocr_bp.py`)
publica los pasos del procesamiento:

- URL: `ws://<host>:4001/<efirma_id>` (o `ws://<host>:4001/ws/<efirma_id>`).
- Suscripción por mensaje: `{"action": "subscribe", "id": "<efirma_id>"}`;
  también `unsubscribe`/`leave` y `ping`.
- Payload emitido (sin cambios respecto al cliente actual):
  `{"efirma_id", "step", "message", "status", "timestamp", "extra"}`.

Variables de entorno:

| Variable           | Default   | Descripción |
|--------------------|-----------|-------------|
| `WS_ENABLED`       | `auto`    | `1`/`0` fuerza/niega. `auto` arranca salvo bajo gunicorn (ver abajo). |
| `WS_HOST`          | `0.0.0.0` | Interfaz de escucha. |
| `WS_PORT`          | `4001`    | Puerto del contrato con el frontend. |
| `WS_PORT_FALLBACK` | `0`       | Puertos extra a probar si el pedido está ocupado. Si se usa, **cambia la URL** y el frontend debe apuntar al puerto nuevo. |
| `WS_START_TIMEOUT` | `5`       | Segundos de espera al bind cuando se arranca con `wait=True`. |

### Un solo proceso, no varios

El estado de suscripciones vive en memoria del proceso: si corren varios
workers (por ejemplo `workers = 3` en `gunicorn_config.py`), el progreso emitido
en un worker no llega al cliente suscrito en otro. Por eso `WS_ENABLED=auto`
**desactiva** el WS bajo gunicorn; el frontend debe usar el progreso persistido:

- `POST /validation/progress?idUsuario=<id>` guarda el paso (`validation_bp.py`).
- `GET /validation/progress?idUsuario=<id>` lo devuelve.

Con un único proceso (`python main.py`, o gunicorn con `workers = 1` y
`WS_ENABLED=1`) el WS funciona completo.

### Diagnóstico

`GET /ws-status` devuelve `{enabled, running, host, port, rooms, subscribers}`.
Si el puerto 4001 ya está tomado por otro proceso, el arranque registra **un**
error indicando el PID/proceso dueño (vía `psutil`) y la app sigue funcionando
sin WS. Para liberarlo en Windows:

```powershell
Get-NetTCPConnection -LocalPort 4001 -State Listen | Select-Object OwningProcess
Stop-Process -Id <PID>
```

El arranque es idempotente: `start_ws_server()` puede llamarse varias veces sin
abrir un segundo puerto.

