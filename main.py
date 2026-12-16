import base64
import faulthandler
import cv2
import ffmpeg
import hmac
import hashlib
import threading
from flask import Flask, request, jsonify
from flask_cors import CORS
from blueprints.recognition_bp import recognition_bp
from blueprints.time_log_bp import time_log_bp
from blueprints.document_detection_bp import document_detection_bp
from blueprints.document_guide_bp import document_guide_bp
import utilities.logs as logs
from reconocimiento import extractFaces, getFrames, faceDetection, movementDetection, frame_to_dataurl
from document_detection import detectDocumentInFrames
import request.controlador_db as controlador_db
from request.controlador_db import close_db_connections
from utilities.utilidades import readDataURL
import os

# Un SIGSEGV de una libreria nativa (Paddle, TensorFlow, OpenCV, etc.) no
# produce traceback Python. Esto deja la pila de cada hebra en el errorlog de
# Gunicorn antes de que el worker termine, para poder ubicar el fallo real.
faulthandler.enable(all_threads=True)

# Directorio base de la aplicacion (independiente del CWD y del SO)
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
from blueprints.country_bp import country_bp
from blueprints.logo_entidad_bp import logo_entidad_bp
from blueprints.ocr_bp import ocr_bp
from blueprints.validation_bp import validation_bp
from blueprints.auth_bp import auth_bp
from PIL import Image
import numpy as np
from werkzeug import Request
from utilities.token_utils import token_required
from utilities.env_config import env_int
from utilities.ws_server import start_ws_server, stop_ws_server, stats as ws_stats
from werkzeug.serving import is_running_from_reloader

app = Flask(__name__)

CORS(app, resources={
  r"/*": {
    "origins": ["http://localhost:5173", "*"],
    "methods": ["POST", "GET", "HEAD", "OPTIONS"],
    "allow_headers": ["Content-Type", "Authorization", "x-api-key", "x-country-code"]
  }
}, supports_credentials=True)
app.config['CORS_HEADER'] = 'Content-type'

Request.max_form_parts = 5000
app.config['MAX_CONTENT_LENGTH'] = 10 * 1024 * 1024

app.register_blueprint(ocr_bp)
app.register_blueprint(validation_bp)
app.register_blueprint(country_bp)
app.register_blueprint(logo_entidad_bp)
app.register_blueprint(document_detection_bp)
app.register_blueprint(document_guide_bp)
app.register_blueprint(time_log_bp)
app.register_blueprint(recognition_bp)
app.register_blueprint(auth_bp)

app.teardown_appcontext(close_db_connections)


# ─── Servidor WebSocket de progreso ───────────────────────────────────────────
# El servidor WS se arranca una sola vez y sólo en el proceso que atiende
# peticiones HTTP. Arrancarlo a nivel de import hacía que el proceso padre del
# reloader de Werkzeug y el hijo compitieran por el puerto 4001 ([Errno 10048]).
_ws_attempted = False
_ws_lock = threading.Lock()


def _ensure_ws_started():
    """Arranque idempotente del WS (un intento por proceso)."""
    global _ws_attempted

    if _ws_attempted:
        return

    with _ws_lock:
        if _ws_attempted:
            return
        _ws_attempted = True
        try:
            start_ws_server(wait=True)
        except Exception as e:
            # Un fallo del WS nunca debe tumbar una petición de validación.
            print(f'[WebSocket] No se pudo iniciar el servidor de progreso: {e}')


@app.before_request
def _start_ws_on_first_request():
    _ensure_ws_started()


@app.route('/ws-status', methods=['GET'])
def ws_status():
    """Estado del servidor WS de progreso (sin datos de usuarios)."""
    return jsonify(ws_stats()), 200


@app.route('/db-status', methods=['GET'])
def db_status():
  country = request.args.get('country')
  if not country:
    return jsonify({"error": "El parámetro 'country' es obligatorio."}), 400

  try:
    conn = controlador_db.get_db(country.upper())
    cursor = conn.cursor()
    cursor.execute("SELECT 1")
    cursor.fetchone()
    cursor.close()
    return jsonify({"status": "connected", "country": country.upper()}), 200
  except Exception as e:
    return jsonify({"status": "error", "country": country.upper(), "message": str(e)}), 500


@app.route('/ping', methods=['POST', 'HEAD'])
def ping():

    _ = request.get_data()

    return jsonify({"message": "pong"}), 200


@app.route('/log', methods=['POST'])
def savelog():
    reqBody = request.get_json()

    logMessage = reqBody.get('message', None)

    path = logs.checkLogsFile()

    logs.addLog(path, logMessage)

    return 'log añadido'

@app.route('/link', methods=['GET'])
@token_required
def getLink():

    id = request.args.get('id')

    data = controlador_db.selectData("SELECT firmador.enlace_temporal FROM pki_firma_electronica.firmador_pki AS firmador WHERE firmador.id = ?;", id)

    return jsonify({"enlace": data[0] if data else None})


# ─── Prueba de vida: muestreo de frames configurable por máquina ──────────────
# getFrames() toma 1 frame cada `interval_ms` milisegundos (no usa un contador de
# frames). 333 ms ≈ 3 fps es el valor histórico; en máquinas con poca CPU/RAM
# conviene subirlo (p. ej. 1000 ms ≈ 1 fps) para leer y analizar menos frames.
DEFAULT_ANTI_SPOOF_FRAME_INTERVAL_MS = 333
MIN_ANTI_SPOOF_FRAME_INTERVAL_MS = 50  # piso: evita intervalos 0/negativos y abuso de CPU
ANTI_SPOOF_FRAME_INTERVAL_MS = env_int(
    "ANTI_SPOOF_FRAME_INTERVAL_MS",
    DEFAULT_ANTI_SPOOF_FRAME_INTERVAL_MS,
    minimum=MIN_ANTI_SPOOF_FRAME_INTERVAL_MS,
)


def _remove_quietly(file_path):
    """Borra un archivo temporal sin propagar errores (limpieza best-effort)."""
    try:
        if os.path.exists(file_path):
            os.remove(file_path)
    except Exception as e:
        print(f"No se pudo eliminar el archivo {file_path}: {e}")


@app.route('/anti-spoof', methods=['POST'])
@token_required
def antiSpoofing():
    path = request.args.get("path")

    # Resolver la ruta contra BASE_DIR para compatibilidad Windows/Linux.
    # Se elimina cualquier separador inicial (/ o \) para evitar rutas absolutas accidentales.
    if path:
        clean = path.lstrip('/').lstrip('\\')
        path = os.path.join(BASE_DIR, clean)

    if not path or not os.path.exists(path):
        return jsonify({"error": "La ruta del archivo no existe o no es válida."}), 400

    video_dir = os.path.join(BASE_DIR, 'videos_normalized')
    os.makedirs(video_dir, exist_ok=True)
    video_name = os.path.splitext(os.path.basename(path))[0] + '_normalized.mp4'
    video = os.path.join(video_dir, video_name)

    # Build ffmpeg command as a list for subprocess
    try:
        ffmpeg.input(path).output(
            video,
            vf="scale='if(gt(iw,640),640,iw)':'if(gt(iw,640),-2,ih)'",
            vcodec='libx264',
            pix_fmt='yuv420p',
            preset='ultrafast',
            crf=28,
            acodec='aac',
            r=str(30),
            movflags='faststart'
        ).run(overwrite_output=True)
    except ffmpeg.Error as e:
        error_msg = e.stderr.decode() if e.stderr else str(e)
        print(f"Error durante la conversión: {error_msg}")
    except Exception as e:
        print(f"Ocurrió un error inesperado durante la conversión: {e}")

    messages = []

    frames = getFrames(video, interval_ms=ANTI_SPOOF_FRAME_INTERVAL_MS)

    # Un intervalo alto (o un video muy corto) puede no dejar ningún frame.
    # Se corta acá para no analizar la imagen placeholder de readDataURL(None).
    if not frames:
        _remove_quietly(video)
        return jsonify({"error": "No se pudieron extraer frames del video."}), 400

    photoDataURL, rostroReferencia, rostrosComparacion = faceDetection(frames)

    # Detectar si en algún frame aparece un documento
    documentDetectionResult = detectDocumentInFrames(frames)

    # Convertir TODOS los frames a dataURLs para devolverlos al cliente
    allFramesDataURLs = [frame_to_dataurl(f) for f in frames]

    photoAccess = readDataURL(photoDataURL)

    result = extractFaces(imageArray=photoAccess, anti_spoofing=True)

    resultDetected = False

    if (result):
        for face in result:
            faceDetected = face.get('detected')
            resultDetected = faceDetected
            if not faceDetected:
                messages.append('No se detectó ningún rostro en la imagen. Por favor, intente nuevamente.')

    movimientoDetectado = movementDetection(rostroReferencia, rostrosComparacion)

    isRealFilter = filter(lambda x: x['isReal'] is not True, result)
    isRealFilter = list(isRealFilter)

    if (movimientoDetectado != 'OK'):
        messages.append('No se pudo validar el movimiento facial. Por favor, intente nuevamente.')

    if (len(isRealFilter) >= 1 and len(photoDataURL) >= 1):
        messages.append('Prueba de vida no superada. Por favor, repita el proceso en un lugar bien iluminado y de frente a la cámara.')

    if documentDetectionResult.get("document_detected"):
        messages.append('Se detectó un documento en el video. Para la prueba de vida solo debe mostrar su rostro, sin documentos.')

    # Delete the normalized video to free disk space
    _remove_quietly(video)

    return jsonify({
        "movimientoDetectado": movimientoDetectado,
        "photo": photoDataURL,
        "photoResult": result,
        # "allFrames": allFramesDataURLs,
        "framesCount": len(allFramesDataURLs),
        "frameIntervalMs": ANTI_SPOOF_FRAME_INTERVAL_MS,
        "messages": messages,
        "faceDetected": resultDetected,
        "documentDetection": documentDetectionResult
    }), 200


@app.route('/get-media', methods=['GET'])
@token_required
def getUserMedia():

  carpetaPruebaVida = "./evidencias-vida"
  
  id = request.args.get("id")
  hash = request.args.get('hash')


  usuarioId, entidadId = [0,0]

  if(id == None):
    usuarioId = controlador_db.obtenerEntidadHash(hash)
    entidadId = usuarioId

    print('usar hash')
  else:
    usuarioId, entidadId = controlador_db.obtenerEntidad(f'SELECT fe.usuario_id,usu.entity_id from pki_firma_electronica.firma_electronica_pki as fe INNER JOIN pki_firma_electronica.firmador_pki fi ON fe.id=fi.firma_electronica_id INNER JOIN usuarios.usuarios usu ON usu.id=fe.usuario_id WHERE fi.id={id}')

    print('usar id')
  pathPrueba = "validacion_independiente"if(id == None) else "firma"

  # pathEntidad = f"{carpetaPruebaVida}/{pathPrueba}/{entidadId}"

  # pathUsuario = f"{pathEntidad}/{usuarioId}"

  pathEntidad =f"{carpetaPruebaVida}/{pathPrueba}/{usuarioId}" if(id is  None) else f"{carpetaPruebaVida}/{pathPrueba}/{entidadId}" 
  pathUsuario = f"{pathEntidad}/{hash}" if id is  None  else f"{pathEntidad}/{usuarioId}"
  
  try:
      image_files = [f for f in os.listdir(pathUsuario) if f.endswith('.jpeg')]
      video_files = [f for f in os.listdir(pathUsuario) if f.endswith('.webm') or f.endswith('.mp4')]
  except Exception as e:
      return jsonify({"evidencias": False})

  if not image_files:
      return jsonify({'error': 'No se encontraron imágenes asociadas al usuario.'}), 404

  if not video_files:
      return jsonify({'error': 'No se encontraron videos asociados al usuario.'}), 404

  image_path = os.path.join(pathUsuario, image_files[0])
  video_path = os.path.join(pathUsuario, video_files[0])

  with open(image_path, "rb") as image_file:
      image_data = image_file.read()
      image_data_url = f"data:image/jpeg;base64,{base64.b64encode(image_data).decode('utf-8')}"

  image_name = os.path.basename(image_path)
  splitedName = image_name.split("_")
  splitedTest = splitedName[1].split("-")
  lifeTest = splitedTest[0].replace('.jpeg', '')

  response = {
      "idCarpetaUsuario": f"{usuarioId}",
      "idCarpetaEntidad": f"{entidadId}",
      "lifeTest": lifeTest,
      "photo": image_data_url,
      "videoHash": os.path.basename(video_path)
  }

  return jsonify(response)

  # result = extractFaces(imageArray=imageArray, anti_spoofing=True)

  # isRealFilter = filter(lambda x: x['isReal'] != True, result)
  # isRealFilter = list(isRealFilter)
  
  # # imageResult = 'OK' if (validationSuccess == 'true' and isRealFilter) else '!OK'
  # imageResultBool = True if (validationSuccess == 'true' and isRealFilter) else False
  
  # if((creadoEntidad and creadoUsuario)or( existenciaCarpetaEntidad and existenciaCarpetaUsuario) or (creadoEntidad and existenciaCarpetaUsuario) or (creadoUsuario and existenciaCarpetaEntidad)):
  #   pathVideo = f"{pathUsuario}/{entidadId}-{usuarioId}.{formato}"
  #   pathImage = f"{pathUsuario}/{entidadId}-{usuarioId}_{imageResult}.jpeg"
    
  #   # Delete all .jpeg images in the user's folder
  #   for file in os.listdir(pathUsuario):
  #       if file.endswith(".jpeg"):
  #           os.remove(os.path.join(pathUsuario, file))
    
  #   video.save(pathVideo)
  #   imageOpen.save(pathImage, format='JPEG')



# @app.route('/anti-spoof', methods=['POST'])
# def antiSpoofing():

#   carpetaPruebaVida = "./evidencias-vida"
  
#   id = request.args.get("id")
#   hash = request.args.get('hash')


#   formato = "webm"

#   video = request.files.get("video")
#   image = request.files.get("image")
#   imageOpen = Image.open(image)
#   imageArray = np.array(imageOpen)
#   validationSuccess = request.form.get("validationSuccess")

#   usuarioId, entidadId = [0,0]

#   if(id == None):
#     usuarioId = controlador_db.obtenerEntidadHash(hash)
#     entidadId = usuarioId

#     print('usar hash')
#   else:
#     usuarioId, entidadId = controlador_db.obtenerEntidad(f'SELECT fe.usuario_id,usu.entity_id from pki_firma_electronica.firma_electronica_pki as fe INNER JOIN pki_firma_electronica.firmador_pki fi ON fe.id=fi.firma_electronica_id INNER JOIN usuarios.usuarios usu ON usu.id=fe.usuario_id WHERE fi.id={id}')

#     print('usar id')
#   pathPrueba = "validacion_independiente"if(id == None) else "firma"

#   pathEntidad = f"{carpetaPruebaVida}/{pathPrueba}/{entidadId}"

#   pathUsuario = f"{pathEntidad}/{usuarioId}"

#   existenciaCarpetaEntidad = os.path.exists(pathEntidad)

#   existenciaCarpetaUsuario = os.path.exists(pathUsuario)

#   creadoEntidad = False
#   creadoUsuario = False

#   if(not existenciaCarpetaEntidad):
#     os.mkdir(pathEntidad)
#     creadoEntidad = True

#   if(not existenciaCarpetaUsuario):
#     os.mkdir(pathUsuario)
#     creadoUsuario = True

#   # result = extractFaces(imageArray=imageArray, anti_spoofing=True)

#   # isRealFilter = filter(lambda x: x['isReal'] != True, result)
#   # isRealFilter = list(isRealFilter)
  
#   lifeTest = 'OK' if (validationSuccess == 'true') else '!OK'
#   imageResultBool = True if (validationSuccess == 'true') else False
  
#   if((creadoEntidad and creadoUsuario)or( existenciaCarpetaEntidad and existenciaCarpetaUsuario) or (creadoEntidad and existenciaCarpetaUsuario) or (creadoUsuario and existenciaCarpetaEntidad)):
#     pathVideo = f"{pathUsuario}/{entidadId}-{usuarioId}.{formato}"
#     pathImage = f"{pathUsuario}/{entidadId}-{usuarioId}_{lifeTest}.jpeg"
    
#     # Delete all .jpeg images in the user's folder
#     for file in os.listdir(pathUsuario):
#         if file.endswith(".jpeg"):
#             os.remove(os.path.join(pathUsuario, file))
    
#     video.save(pathVideo)
#     imageOpen.save(pathImage, format='JPEG')

#   return jsonify({"result":imageResultBool})

@app.route('/liveness-test', methods=['POST'])
@token_required
def livenessTest():
    # Base directory for storing evidence
    carpetaPruebaVida = "./evidencias-vida"
    
    # Retrieve query parameters
    id = request.args.get("id")
    hash = request.args.get('hash')
    
    # File format for video
    formato = "webm"

    # Retrieve files from the request
    video = request.files.get("video")
    image = request.files.get("image")
    if not video or not image:
        return jsonify({"error": "Debe adjuntar los archivos de video e imagen requeridos."}), 400

    # Open the image and convert it to a NumPy array
    try:
        imageOpen = Image.open(image)
        imageArray = np.array(imageOpen)
    except Exception as e:
        return jsonify({"error": f"Failed to process image: {str(e)}"}), 500

    # Retrieve validation success flag
    validationSuccess = request.form.get("validationSuccess")

    # Initialize user and entity IDs
    usuarioId, entidadId = [0, 0]

    # Determine user and entity IDs based on the presence of 'id' or 'hash'
    if id is None:
        usuarioId = controlador_db.obtenerEntidadHash(hash)
        entidadId = usuarioId
        print('Using hash to identify user and entity')
    else:
        query = f'''
        SELECT fe.usuario_id, usu.entity_id 
        FROM pki_firma_electronica.firma_electronica_pki AS fe
        INNER JOIN pki_firma_electronica.firmador_pki fi ON fe.id = fi.firma_electronica_id
        INNER JOIN usuarios.usuarios usu ON usu.id = fe.usuario_id
        WHERE fi.id = {id}
        '''
        usuarioId, entidadId = controlador_db.obtenerEntidad(query)
        print('Using ID to identify user and entity')

    # Determine the path for storing evidence
    pathPrueba = "validacion_independiente" if id is None else "firma"
    pathEntidad =f"{carpetaPruebaVida}/{pathPrueba}/{usuarioId}" if(id is  None) else f"{carpetaPruebaVida}/{pathPrueba}/{entidadId}" 
    pathUsuario = f"{pathEntidad}/{hash}" if id is  None  else f"{pathEntidad}/{usuarioId}"

    # Create directories if they do not exist
    try:
        if not os.path.exists(pathEntidad):
            os.makedirs(pathEntidad)  # Create parent directories if needed
            print(f"Created directory: {pathEntidad}")
        if not os.path.exists(pathUsuario):
            os.makedirs(pathUsuario)  # Create parent directories if needed
            print(f"Created directory: {pathUsuario}")
    except Exception as e:
        return jsonify({"error": f"Failed to create directories: {str(e)}"}), 500

    # Determine the validation result
    lifeTest = 'OK' if validationSuccess == 'true' else '!OK'
    imageResultBool = True if validationSuccess == 'true' else False

  
    pathVideo =f"{pathUsuario}/ {video.filename}" if id is None else  f"{pathUsuario}/{id}-{video.filename}"
    pathImage = f"{pathUsuario}/{hash}_{lifeTest}.jpeg" if id is None else f"{pathUsuario}/{id}-{video.filename}_{lifeTest}.jpeg"

    # Delete all existing .jpeg files in the user's folder before saving the new image
    try:
        for file in os.listdir(pathUsuario):
            if file.endswith(".jpeg"):
                os.remove(os.path.join(pathUsuario, file))
                print(f"Deleted file: {file}")
    except Exception as e:
        return jsonify({"error": f"Failed to clean up old files: {str(e)}"}), 500

    # Save the video and image files
    try:
        video.save(pathVideo)
        print(f"Saved video to: {pathVideo}")
    except Exception as e:
        return jsonify({"error": f"Failed to save video: {str(e)}"}), 500

    try:
        imageOpen.save(pathImage, format='JPEG')
        print(f"Saved image to: {pathImage}")
    except Exception as e:
        return jsonify({"error": f"Failed to save image: {str(e)}"}), 500

    # Return the result of the validation
    return jsonify({"result": imageResultBool})

@app.route('/obtener-usuario', methods=['GET'])
@token_required
def getUser():

  id = request.args.get('id')

  user = controlador_db.getUser('documento_usuario',id)

  return jsonify({'user':user})


@app.route('/obtener-evidencias', methods=['GET'])
@token_required
def obtenerEvidencias():

  id = request.args.get('id')
  tipo = request.args.get('tipo')

  usuario = controlador_db.getUser('documento_usuario', id)

  idEvidencias = usuario[6]
  idEvidenciasAdicionales = usuario[7]

  return jsonify({'idEvidencias': idEvidencias, 'idEvidenciasAdicionales': idEvidenciasAdicionales, "tipo": tipo})


@app.route('/comprobacion-proceso', methods=['GET'])
@token_required
def comprobacionProceso():
    idUsuarioEFirma = request.args.get('idUsuarioEFirma')

    peticionProceso = controlador_db.comprobarProceso(idUsuarioEFirma)

    if peticionProceso:
        return jsonify(peticionProceso)
    else:
        return jsonify({"validaciones": 0, "estado": ""})


# Load webhook secret from environment
YCLOUD_WEBHOOK_SECRET = os.getenv("YCLOUD_WEBHOOK_SECRET")

@app.route('/webhook/ycloud', methods=['POST'])
def ycloud_webhook():
    """
    Ruta para recibir webhooks de YCloud WhatsApp.
    Realiza la verificación de la firma digital (YCloud-Signature) si se ha configurado la variable de entorno YCLOUD_WEBHOOK_SECRET.
    """
    signature_header = request.headers.get("YCloud-Signature")
    payload_bytes = request.get_data()
    payload = payload_bytes.decode("utf-8")

    # Verificar la firma si la clave secreta está configurada
    if YCLOUD_WEBHOOK_SECRET:
        if not signature_header:
            log_path = logs.checkLogsFile()
            logs.addLog(log_path, "YCloud Webhook Error: Falta la cabecera YCloud-Signature.")
            return jsonify({"error": "Missing signature header"}), 401

        try:
            # El formato esperado es: t={timestamp},s={signature}
            parts = dict(part.split('=') for part in signature_header.split(','))
            timestamp = parts.get('t')
            received_sig = parts.get('s')

            if not timestamp or not received_sig:
                raise ValueError("Formato de cabecera YCloud-Signature inválido")

            # Construir la firma esperada: {timestamp}.{body}
            signed_payload = f"{timestamp}.{payload}"
            expected_sig = hmac.new(
                YCLOUD_WEBHOOK_SECRET.encode('utf-8'),
                signed_payload.encode('utf-8'),
                hashlib.sha256
            ).hexdigest()

            if not hmac.compare_digest(expected_sig, received_sig):
                log_path = logs.checkLogsFile()
                logs.addLog(log_path, f"YCloud Webhook Error: Firma inválida. Esperada: {expected_sig}, Recibida: {received_sig}")
                return jsonify({"error": "Invalid signature"}), 401

        except Exception as e:
            log_path = logs.checkLogsFile()
            logs.addLog(log_path, f"YCloud Webhook Error: Falló la verificación de la firma: {str(e)}")
            return jsonify({"error": "Signature verification failed"}), 401
    else:
        # Registrar una advertencia de que no se está verificando la firma
        log_path = logs.checkLogsFile()
        logs.addLog(log_path, "YCloud Webhook Warning: YCLOUD_WEBHOOK_SECRET no está configurado. Se omite la verificación de firma.")

    # Procesar el cuerpo del webhook
    try:
        data = request.get_json(silent=True) or {}
        log_path = logs.checkLogsFile()
        logs.addLog(log_path, f"YCloud Webhook Recibido: {data}")

        # Aquí se puede procesar el evento recibido (ej. actualizar estado en DB, responder mensajes, etc.)
        
    except Exception as e:
        log_path = logs.checkLogsFile()
        logs.addLog(log_path, f"YCloud Webhook Error al procesar datos: {str(e)}")
        return jsonify({"error": "Error processing webhook body"}), 500

    return jsonify({"status": "received"}), 200



@app.route('/upload-video', methods=['POST'])
@token_required
def uploadVideo():
    """Recibe un video via multipart/form-data (campo 'video_data')
    y lo guarda en ./videos/. Devuelve la ruta relativa del archivo."""
    from werkzeug.utils import secure_filename

    country = request.args.get('country')
    video = request.files.get('video_data')
    if not video:
        return jsonify({'error': "El campo 'video_data' es requerido."}), 400

    # Nombre del archivo enviado por el usuario
    filename = secure_filename(video.filename or 'video.webm')

    if country:
        clean_country = secure_filename(country.strip())
        video_dir = os.path.join(BASE_DIR, 'videos', clean_country)
        ruta = 'videos/{}/{}'.format(clean_country, filename)
    else:
        video_dir = os.path.join(BASE_DIR, 'videos')
        ruta = 'videos/{}'.format(filename)

    os.makedirs(video_dir, exist_ok=True)
    filepath = os.path.join(video_dir, filename)

    try:
        video.save(filepath)
    except Exception as e:
        return jsonify({'error': 'No se pudo guardar el video: {}'.format(str(e))}), 500

    return jsonify({'ruta': ruta}), 200


@app.route('/', methods=['GET'])
def health():
    return 'Servicio activo'


if __name__ == "__main__":
    # Con el reloader de Werkzeug hay dos procesos: el padre sólo vigila
    # archivos y el hijo es el que atiende peticiones. El servidor WS debe
    # vivir únicamente en el proceso que atiende, o el bind del puerto falla
    # con [Errno 10048] en el otro.
    debug = os.environ.get("FLASK_DEBUG", "1").strip().lower() not in ("0", "false", "no", "off")
    use_reloader = debug

    if is_running_from_reloader() or not use_reloader:
        _ensure_ws_started()

    try:
        app.static_folder = '.'
        app.run(debug=debug, host="0.0.0.0", port=4000, use_reloader=use_reloader)
    except Exception as e:
        # e will contain the actual error message
        print(f'An unexpected error occurred: {e}')
        print('El programa se detuvo debido a un error.')
    finally:
        stop_ws_server()
        print('programa finalizado')
