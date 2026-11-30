import uuid
from flask import Blueprint, request, jsonify
import request.controlador_db as controlador_db
import json
from reconocimiento import orientacionImagen, antiSpoofingTest
from utilities.utilidades import cv2Blob, getBrowser, readDataURL, recorteData, saveYoloCrops, stringBool
from request.eKYC import ekycDataDTO,ekycRules, getAdminToken, getSession, getValidationMedia, getVideoToken, getRequest, getSessionStatus
from mrz import validateMRZ, hasMRZ
from utilities.check_result import results, OCR_MATCH_THRESHOLD, MRZ_MATCH_THRESHOLD, OCR_AVERAGE_THRESHOLD
from lector_codigo import hasBarcode
from request.callback_request import callbackRequest
import hashlib
import urllib.parse
import os
import requests
import base64

from utilities.utilidades import removeAccents
from utilities.token_utils import token_required
from utilities.progress_store import save_progress, get_progress, delete_progress
import utilities.logs as logs
import time
import document_detection



validation_bp = Blueprint('validation', __name__, url_prefix="/validation")

# Raiz de almacenamiento de los recortes generados por YOLO.
# En produccion debe apuntar a un volumen montado, de lo contrario los ficheros
# se pierden en cada `docker compose up -d --build`.
RECORTES_DIR = os.getenv("RECORTES_DIR", "./recortes")



@validation_bp.route('/webhook-lleida', methods=['POST'])
def webhook():

  reqBody = request.get_json()

  return jsonify({'180.45':'no response'})

@validation_bp.route('/callback', methods=['POST'])
def callback():

  reqBody = request.get_json()
  data_str = str(reqBody) 
  with open('archivo.txt', 'a') as file: 
      file.write(data_str + '\n') 
  return 'Datos añadidos al archivo', 200

@validation_bp.route('/validation-provider', methods=['GET'])
@token_required
def validationProvider():

  entityId = request.args.get('entityId')

  selectProvider = controlador_db.selectProvider(id=entityId)

  print(selectProvider)

  validationProvider = selectProvider

  return jsonify({"provider": validationProvider})



@validation_bp.route('/check-validation', methods=['GET'])
@token_required
def checkValidation():

  userSignId = request.args.get("efirmaId")
  userHash = request.args.get('hash')

  if(userHash != None):


    checkVal = controlador_db.checkValidation(f"""
    SELECT ev.id, ev.estado_verificacion 
FROM pki_validacion.documento_usuario AS doc
INNER JOIN pki_validacion.evidencias_adicionales ev ON doc.id_evidencias_adicionales = ev.id
INNER JOIN pki_validacion.parametros_validacion AS params ON params.parametros_hash = doc.id_usuario
WHERE params.parametros_hash = '{userHash}'
ORDER BY ev.id DESC
LIMIT 1
""")

    return jsonify({'results':checkVal})

  checkVal = controlador_db.checkValidation(f"""SELECT ev.id, ev.estado_verificacion 
    FROM pki_validacion.documento_usuario AS doc
    INNER JOIN pki_validacion.evidencias_adicionales AS ev ON doc.id_evidencias_adicionales = ev.id
    WHERE doc.id_usuario_efirma = {userSignId}
    ORDER BY ev.id DESC
    LIMIT 1;""")


  return jsonify({"results": checkVal})


@validation_bp.route('/validation-params', methods=['GET'])
@token_required
def validationParams():

    userSignId = request.args.get('efirmaId')
    userHash = request.args.get('hash')

    if (userHash is not None):
        validationParameters = controlador_db.selectValidationParams(id=userHash, query="""SELECT usu_ent.tipo_validacion, usu_ent.porcentaje_acierto, usu_ent.intentos_documentos, usu_ent.intentos_rostro FROM usuarios.entidades AS usu_ent 
        inner join usuarios.usuarios AS usu ON usu.entity_id = usu_ent.entity_id
        INNER JOIN pki_validacion.parametros_validacion AS params ON usu.id = params.id_usuario 
        WHERE params.parametros_hash = ?""")

        params = {
            "validationAttendance": validationParameters[0],
            "validationPercent": validationParameters[1],
            "documentsTries": validationParameters[2],
            "faceTries": validationParameters[3]
        }
        return jsonify(params)

    validationParameters = controlador_db.selectValidationParams(id=userSignId, query="""
      SELECT ent.tipo_validacion, ent.porcentaje_acierto, ent.intentos_documentos, ent.intentos_deteccion, ent.intentos_rostro from pki_firma_electronica.firmador_pki fir
      INNER JOIN pki_firma_electronica.firma_electronica_pki AS fe ON fe.id = fir.firma_electronica_id
      INNER JOIN usuarios.usuarios AS usu ON usu.id = fe.usuario_id
      INNER JOIN usuarios.entidades AS ent ON ent.entity_id = usu.entity_id WHERE fir.id = ?
    """)

    params = {
      "validationAttendance": validationParameters[0],
      "validationPercent": validationParameters[1],
      "documentsTries": validationParameters[2],
      "detectionTries": validationParameters[3],
      "faceTries": validationParameters[4]
    }

    return jsonify(params)


@validation_bp.route('/validation-lleida', methods=['POST'])
def lleidaValidation():

  userSignId = request.args.get('efirmaId')

  externalId = "0132456"

  reqJson = request.get_json()

  userCoords = reqJson['coords'].split(',')

  userLatitude ='0' if(len(userCoords) <= 1) else  userCoords[0]

  userLongitude = '0' if(len(userCoords) <= 1) else  userCoords[1]

  userIp = reqJson['ip']

  userDevice = reqJson['userDevice']

  userBrowser = getBrowser(userDevice)

  callDate = reqJson['date']

  callHour = reqJson['hour']

  callId = reqJson['callId']

  privateIp = controlador_db.obtenerIpPrivada()

  signData = getRequest(url=f"https://honducert.firma.e-custodia.com/fe-back/api/Firmador/{userSignId}")

  extractData = {
  }

  userSignData = {
    "nombre": "",
    "apellido": "",
    "correo": "",
    "tipoDocumento": "",
    "documento": ""
  }

  if('dato' in signData):

    extractData = signData['dato']

    userSignData = {
      "nombre": extractData['nombre'],
      "apellido": extractData['apellido'],
      "correo": extractData['correo'],
      "tipoDocumento": extractData['tipoDocumento'],
      "documento": extractData['documento']
    }


  adminToken = getAdminToken()

  if(adminToken == False):
    return jsonify({"error": "error generating the admin token"}), 400

  sessionStatus = getSessionStatus(callId=callId, auth=adminToken)

  selfie = getValidationMedia(callId=callId, externalId=externalId, mediaType='FACE', auth=adminToken)

  front_ID = getValidationMedia(callId=callId, externalId=externalId, mediaType='ID_FRONT', auth=adminToken)

  back_ID = getValidationMedia(callId=callId, externalId=externalId, mediaType='ID_BACK', auth=adminToken)

  validationInfo = getValidationMedia(callId=callId, externalId=externalId, mediaType='VALIDATION_INFO', auth=adminToken)

  validationCheck = getValidationMedia(callId=callId, externalId=externalId, mediaType='VALIDATION_CHECK', auth=adminToken)

  eKYCValidation = ekycDataDTO(validationInfo, userSignData)

  ekycExtractedRules, validRules = ekycRules(validationInfo)

  # isValid = 'Verificado' if(validRules == eKYCValidation['faceResult']) else 'No verificado'

  tableColumns = ('selfie','anverso_documento','reverso_documento','info_validacion','check_validacion','reglas_negocio','callId')
  insertValues = (selfie, front_ID, back_ID, validationInfo, validationCheck, ekycExtractedRules,callId)

  insertDataId = controlador_db.insertTabla(columns=tableColumns, table='validacion_raw', values=insertValues)

  userEvidenceColumns = ('anverso_documento', 'reverso_documento', 'foto_usuario','estado_verificacion', 'tipo_documento')
  userEvidenceValues = (front_ID, back_ID, selfie, '', '')

  insertUserEvidenceId = controlador_db.insertTabla(columns=userEvidenceColumns, table='evidencias_usuario', values=userEvidenceValues)

  userAditionalsColumns = ('estado_verificacion', 'dispositivo', 'navegador', 'ip_privada','latitud','longitud','hora','fecha','ip_publica','validacion_nombre_ocr','validacion_apellido_ocr','validacion_documento_ocr', 'nombre_ocr','apellido_ocr','documento_ocr', 'id_carpeta_entidad','id_carpeta_usuario','validacion_vida','proveedor_validacion', 'mrz','codigo_barras')
  userAditionalsValues = (sessionStatus, userDevice, userBrowser, privateIp, userLatitude, userLongitude, callHour, callDate, userIp, eKYCValidation['name']['ocrPercent'], eKYCValidation['surname']['ocrPercent'],eKYCValidation['document']['ocrPercent'], eKYCValidation['name']['ocrData'],eKYCValidation['surname']['ocrData'],eKYCValidation['document']['ocrData'], 0, 0, 'OK' if(validRules) else '!OK', f'lleida {callId}', '','')
  # userAditionalsValues = ("verificado", userDevice, userBrowser, privateIp, userLatitude, userLongitude, callHour, callDate, userIp, 0, 0, 0, '','', '', 0, 0, '', f'lleida {callId}')

  insertUserAditionalsId = controlador_db.insertTabla(columns=userAditionalsColumns, table='evidencias_adicionales', values=userAditionalsValues)
  
  userValidationColumns = ('nombres', 'apellidos', 'numero_documento', 'tipo_documento', 'email', 'id_evidencias', 'id_evidencias_adicionales', 'id_usuario_efirma')
  userValidationValues = (userSignData['nombre'].lower(), userSignData['apellido'].lower(), userSignData['documento'], userSignData['tipoDocumento'].lower(), userSignData['correo'], insertUserEvidenceId, insertUserAditionalsId, int(userSignId))

  insertUserValidationId = controlador_db.insertTabla(columns=userValidationColumns, table='documento_usuario', values=userValidationValues)

  return jsonify({
    "validationRawDataId": insertDataId,
    "userValidationId": insertUserValidationId,
    "userSignId":userSignId
  }), 200

@validation_bp.route('/cbs/get-session', methods=['POST'])
def createSession():

  reqBody = request.get_json()

  token = getVideoToken()

  sessionHeader = {
    'Authorization': f"Bearer {token}"
  }

  data = {
    "externalId": "0132456",
    "userClientIP": "8.8.8.8",
    "latitude": reqBody['latitude'],
    "longitude": reqBody['longitude'],
    "userAgentHeader": "Mozilla/5.0 (Windows NT 6.1; Win64; x64; rv:47.0) Gecko/20100101 Firefox/47.0"
  }

  sessionRes = getSession(sessionData=data, sessionHeaders=sessionHeader)

  return jsonify({
    "status": "200",
    "message": "Session created",
    "action": "create_session_response",
    "riuSessionId": sessionRes['riuSessionId'],
    "callToken": sessionRes['callToken'],
    "adminToken": token,
    "mediaServerUrl": sessionRes['mediaServerUrl'],
    "riuCoreUrl": sessionRes['riuCoreUrl']
  })


@validation_bp.route('/crear', methods=['POST'])
def testingCal():

  reqHeaders = request.headers
  apiKey = reqHeaders.get('X-Api-Key')

  reqBody = request.get_json()
  userId = reqBody['idUsuario']
  redirection = reqBody['redireccion']
  callback = reqBody['callback']
  typeValidation = reqBody['tipo']

  name = reqBody['nombre']
  lastName = reqBody['apellido']
  document = reqBody['documento']
  documentType = reqBody['tipoDocumento']
  email = reqBody['correo']

  dataAvaible = reqBody['dataDisponible']

  userInfo = controlador_db.selectAPIKey(userId)

  userApiKey = userInfo[0]
  isValid = True if apiKey == userApiKey else False

  livenessTest = controlador_db.selectData(f'''SELECT ent.validacion_vida FROM usuarios.entidades AS ent 
  INNER JOIN usuarios.usuarios AS usu ON usu.entity_id = ent.entity_id
  WHERE usu.id = {userId}''', ())

  livenessTest = livenessTest[0]
  livenessTest = True if(livenessTest == 1) else False
  print(livenessTest)

  if(isValid):
    unique_id = uuid.uuid4()

    queryParams = f'?id={unique_id}'
    encodedParams = urllib.parse.quote(queryParams)
    hashParams = hashlib.sha256(encodedParams.encode())
    hashHex = hashParams.hexdigest()

    paramsColumns = ('id_usuario','callback','redireccion','parametros_hash', 'nombre', 'apellido', 'documento', 'tipo_documento', 'email', 'tipo_validacion', 'uso_modelo')
    paramsValues = (userId,callback, redirection, hashHex, name if(dataAvaible) else None, lastName if(dataAvaible) else None, document if(dataAvaible) else None, documentType, email, typeValidation, 'modelo' if(not dataAvaible) else None)
    paramsInsert = controlador_db.insertTabla(paramsColumns, 'parametros_validacion', paramsValues)

    #callback

    subdomain = 'desarrollo'

    callbackRequest([callback, userApiKey], {
    'claveApi':userApiKey,
    'estadoValidacion': 'iniciando validacion',
    'tipoValidacion': typeValidation,
    'idUsuario': int(userId),
    'idValidacion': paramsInsert,
    'hashValidacion': hashHex,
    'direccionValidacion': f'https://{subdomain}.e-custodia.com/validacion-vida?hash={hashHex}' if(livenessTest) else f'https://{subdomain}.e-custodia.com/validacion/#/ekyc/validation/{hashHex}'
    }
    )

    res = {
      'idUsuario': int(userId),
      'idValidacion': paramsInsert,
      'hashValidacion': hashHex,
      'direccionValidacion':  f'https://{subdomain}.e-custodia.com/validacion-vida?hash={hashHex}' if(livenessTest) else f'https://{subdomain}.e-custodia.com/validacion/#/ekyc/validation/{hashHex}'
    }

    return jsonify(res)

  return 'La api key es invalida'

@validation_bp.route('/get-user', methods=['GET'])
@token_required
def getInfo():
  firmador_id = request.args.get('id')
  pais = request.args.get('pais')

  if not firmador_id:
    return jsonify({'error': 'El parámetro id es requerido'}), 400

  row = controlador_db.selectData(
    '''SELECT
      f_pki.id,
      f_pki.firma_electronica_id,
      f_pki.nombre,
      f_pki.apellido,
      f_pki.correo,
      f_pki.tipo_documento,
      f_pki.documento,
      f_pki.evidencias_cargadas,
      f_pki.evidencias_voz,
      f_pki.enlace_temporal,
      f_pki.orden_firma,
      f_pki.tipo_firmador,
      f_pki.tipo_firma,
      f_pki.ubicacion_x_firma,
      f_pki.ubicacion_y_firma,
      f_pki.logo_firma,
      f_pki.ubicacion,
      f_pki.motivo,
      f_pki.usuario_final_predeterminado,
      f_pki.requiere_firma_grafica,
      f_pki.fecha_creacion,
      f_pki.fecha_actualizacion
    FROM pki_firma_electronica.firmador_pki AS f_pki
    WHERE f_pki.id = ?''',
    firmador_id,
    pais=pais.upper() if pais else None
  )

  if not row:
    return jsonify({'error': 'Firmador no encontrado'}), 404

  return jsonify({'dato': {
    'id': row[0],
    'firmaElectronicaId': row[1],
    'nombre': row[2],
    'apellido': row[3],
    'correo': row[4],
    'tipoDocumento': row[5],
    'documento': row[6],
    'evidenciasCargadas': bool(row[7]) if row[7] is not None else False,
    'evidenciasVoz': bool(row[8]) if row[8] is not None else False,
    'enlaceTemporal': row[9],
    'ordenFirma': row[10],
    'tipoFirmador': row[11],
    'tipoFirma': row[12],
    'ubicacionXFirma': row[13],
    'ubicacionYFirma': row[14],
    'logoFirma': row[15] if row[15] else '',
    'ubicacion': row[16] if row[16] else '',
    'motivo': row[17] if row[17] else '',
    'usuarioFinalPredeterminado': row[18] if row[18] else '',
    'requiereFirmaGrafica': bool(row[19]) if row[19] is not None else False,
    'fechaCreacion': row[20].isoformat() if hasattr(row[20], 'isoformat') else row[20],
    'fechaActualizacion': row[21].isoformat() if hasattr(row[21], 'isoformat') else row[21]
  }})

@validation_bp.route('/get-livenesstest', methods=['GET'])
@token_required
def getLivenessTest():

  signerId = request.args.get('id')
  userHash = request.args.get('hash')

  livenessTest = None

  if(signerId):
    livenessTest = controlador_db.selectData(f'''SELECT ent.validacion_vida FROM usuarios.entidades AS ent 
    INNER JOIN usuarios.usuarios AS usu ON usu.entity_id = ent.entity_id
    INNER JOIN pki_firma_electronica.firma_electronica_pki AS firma ON firma.usuario_id = usu.id
    INNER JOIN pki_firma_electronica.firmador_pki AS firmador ON firmador.firma_electronica_id = firma.id
    WHERE firmador.id = {signerId}''', ())
  
  if(userHash):
    livenessTest = controlador_db.selectData(f'''SELECT ent.validacion_vida FROM usuarios.entidades AS ent 
    INNER JOIN usuarios.usuarios AS usu ON usu.entity_id = ent.entity_id
    INNER JOIN pki_validacion.parametros_validacion AS params ON params.id_usuario = usu.id
    WHERE params.parametros_hash = '{userHash}'
    ''', ())

  print(livenessTest)

  livenessTest = livenessTest[0] if (len(livenessTest) >=1 ) else 0
  livenessTest = True if(livenessTest == 1) else False

  return jsonify({'validacionVida':livenessTest})


@validation_bp.route('/test', methods=['POST'])
def test():

  length = request.headers.get('Content-Length')

  print(f"peso del contenido: {length}")

  return ''


@validation_bp.route('/progress', methods=['POST'])
# @token_required
def saveValidationProgress():

  idUsuario = request.args.get('idUsuario') or request.args.get('efirmaId')
  country = request.args.get('country')
  paso = request.args.get('paso')

  if not idUsuario:
    return jsonify({'error': 'El parámetro idUsuario es requerido'}), 400

  if paso is not None and not paso.isdigit():
    return jsonify({'error': 'El parámetro paso debe ser un número entero'}), 400

  data = request.get_json(silent=True)

  if data is None:
    return jsonify({'error': 'El cuerpo debe ser un JSON válido'}), 400

  if paso is not None:
    data['paso'] = int(paso)

  try:
    path = save_progress(idUsuario, data, country=country)
  except ValueError as e:
    return jsonify({'error': str(e)}), 400
  except Exception as e:
    return jsonify({'error': f'No se pudo guardar el progreso: {str(e)}'}), 500

  return jsonify({
    'saved': True,
    'idUsuario': idUsuario,
    'country': os.path.basename(os.path.dirname(path)),
    'paso': int(paso) if paso is not None else None
  }), 200


@validation_bp.route('/progress', methods=['GET'])
# @token_required
def getValidationProgress():

  idUsuario = request.args.get('idUsuario') or request.args.get('efirmaId')
  country = request.args.get('country')

  if not idUsuario:
    return jsonify({'error': 'El parámetro idUsuario es requerido'}), 400

  try:
    progress = get_progress(idUsuario, country=country)
  except ValueError as e:
    return jsonify({'error': str(e)}), 400
  except Exception as e:
    return jsonify({'error': f'No se pudo leer el progreso: {str(e)}'}), 500

  if progress is None:
    return jsonify({'error': 'No hay progreso guardado para este usuario'}), 404

  return jsonify(progress), 200

class Type3PayloadError(ValueError):
  """El cuerpo de /validation/type-3 no cumple el contrato esperado."""


class Type3ServerError(Exception):
  """Falta configuracion o fallo interno al preparar la validacion."""


def _estadoBooleano(valor):
  """Normaliza los estados que llegan del front (/document/validate usa bool)."""
  if isinstance(valor, bool):
    return valor
  if isinstance(valor, (int, float)):
    return valor == 1
  if valor is None:
    return False
  texto = removeAccents(str(valor).strip())
  return texto in ('OK', 'TRUE', '1', 'SI', 'VERDADERO', 'VERIFIED')


def _texto(valor, nombre, requerido=True, defecto=''):
  if valor is None:
    if requerido:
      raise Type3PayloadError(f"falta el campo '{nombre}'")
    return defecto

  texto = str(valor).strip()

  if requerido and not texto:
    raise Type3PayloadError(f"el campo '{nombre}' no puede estar vacio")

  return texto


def _numero(valor, nombre, defecto=0, entero=False, minimo=None, maximo=None):
  if isinstance(valor, bool):
    raise Type3PayloadError(f"el campo '{nombre}' debe ser numerico")

  if valor is None or valor == '':
    if defecto is None:
      return None
    numero = float(defecto)
  else:
    try:
      numero = float(valor)
    except (TypeError, ValueError):
      raise Type3PayloadError(f"el campo '{nombre}' debe ser numerico")

  if entero:
    if numero != int(numero):
      raise Type3PayloadError(f"el campo '{nombre}' debe ser un entero")
    numero = int(numero)

  if minimo is not None and numero < minimo:
    raise Type3PayloadError(f"el campo '{nombre}' debe ser mayor o igual a {minimo}")

  if maximo is not None and numero > maximo:
    raise Type3PayloadError(f"el campo '{nombre}' debe ser menor o igual a {maximo}")

  return numero


def _jsonDefault(valor):
  if hasattr(valor, 'item'):
    try:
      return valor.item()
    except Exception:
      pass

  if hasattr(valor, 'tolist'):
    try:
      return valor.tolist()
    except Exception:
      pass

  if hasattr(valor, 'isoformat'):
    try:
      return valor.isoformat()
    except Exception:
      pass

  return str(valor)


def _jsonSeguro(valor, defecto='{}'):
  if valor is None or valor == '':
    return defecto

  if isinstance(valor, str):
    return valor

  try:
    return json.dumps(valor, ensure_ascii=False, default=_jsonDefault)
  except (TypeError, ValueError):
    return defecto


def _resolverClaveDocumento(config, tipoDocumento):
  """Busca la clave real del JSON de pais aunque cambien acentos o mayusculas."""
  if not isinstance(config, dict):
    return None

  if tipoDocumento in config:
    return tipoDocumento

  objetivo = removeAccents(str(tipoDocumento)).strip().upper()

  for clave in config:
    if removeAccents(str(clave)).strip().upper() == objetivo:
      return clave

  return None


def _esOpcional(entrada):
  return isinstance(entrada, dict) and bool(entrada.get('optional'))


def _aplicaConfig(entrada):
  """True si algun lado del documento declara MRZ/codigo de barras.

  Soporta las dos formas historicas del JSON de pais: booleanos por lado y
  listas [habilitado, tipo, tbr] por lado.
  """
  if not isinstance(entrada, dict):
    return False

  for clave, valor in entrada.items():
    if clave in ('optional', 'mrzLetter', 'type', 'tipo'):
      continue

    if isinstance(valor, (list, tuple)):
      if valor and bool(valor[0]):
        return True
    elif bool(valor):
      return True

  return False


def _mrzJson(mrz):
  extracted = mrz['extractedData']

  return {
    'code': mrz['code'],
    'data': {
      'name': mrz['data'].get('name', ''),
      'lastName': mrz['data'].get('lastName', '')
    },
    'percentage': {
      'name': mrz['percentages']['name'],
      'lastName': mrz['percentages']['lastName']
    },
    'extractedData': {
      'name': extracted.get('name', ''),
      'lastName': extracted.get('lastName', ''),
      'documentNumber': extracted.get('documentNumber', ''),
      'dateOfBirth': extracted.get('dateOfBirth', ''),
      'expirationDate': extracted.get('expirationDate', ''),
      'nationality': extracted.get('nationality', ''),
      'sex': extracted.get('sex', ''),
      'mrzType': extracted.get('mrzType', '')
    }
  }


def _paramsAutoritativos(idUsuario, country):
  """Lee los parametros del firmador. Devuelve None si no hay fila o falla."""
  query = """
    SELECT ent.tipo_validacion, ent.porcentaje_acierto, ent.intentos_rostro
    FROM pki_firma_electronica.firmador_pki AS fir
    INNER JOIN pki_firma_electronica.firma_electronica_pki AS fe ON fe.id = fir.firma_electronica_id
    INNER JOIN usuarios.usuarios AS usu ON usu.id = fe.usuario_id
    INNER JOIN usuarios.entidades AS ent ON ent.entity_id = usu.entity_id
    WHERE fir.id = %s
  """

  try:
    row = controlador_db.selectValidationParams(id=idUsuario, query=query, pais=country)
  except Exception as e:
    logs.addLog(logs.checkLogsFile(), f"type-3 {idUsuario}: no se pudieron leer parametros: {e}")
    return None

  if not row or len(row) < 2 or row[0] is None:
    return None

  return {
    'attendance': row[0],
    'percent': row[1],
    'faceTries': row[2] if len(row) > 2 else None
  }


def _leerType3(req):
  """Valida y normaliza el cuerpo completo antes de tocar la base de datos."""
  idUsuario = req.args.get('idUsuario', type=int)

  if not idUsuario or idUsuario <= 0:
    raise Type3PayloadError("el parametro 'idUsuario' es requerido y debe ser positivo")

  tipo = req.args.get('tipo', type=int)

  body = req.get_json(silent=True)

  if not isinstance(body, dict):
    raise Type3PayloadError('el cuerpo debe ser un JSON valido')

  info = body.get('info')
  signer = body.get('signInfo')
  liveness = body.get('livenessTest')
  params = body.get('params')
  documentValidation = body.get('documentValidation')

  for nombre, valor in (
    ('info', info),
    ('signInfo', signer),
    ('livenessTest', liveness),
    ('params', params),
    ('documentValidation', documentValidation)
  ):
    if not isinstance(valor, dict):
      raise Type3PayloadError(f"'{nombre}' debe ser un objeto")

  nombre = _texto(signer.get('nombre'), 'signInfo.nombre')
  apellido = _texto(signer.get('apellido'), 'signInfo.apellido')
  documento = _texto(signer.get('documento'), 'signInfo.documento')
  email = _texto(signer.get('correo'), 'signInfo.correo', requerido=False)
  country = _texto(signer.get('pais'), 'signInfo.pais').upper()

  if country not in controlador_db.DB_CONFIGS:
    soportados = ', '.join(sorted(controlador_db.DB_CONFIGS))
    raise Type3PayloadError(f"pais no soportado: {country}. Soportados: {soportados}")

  try:
    config = controlador_db.getPaisConfig(country, pais=country)
  except ValueError as e:
    raise Type3ServerError(str(e))

  if not config:
    raise Type3ServerError(f"no hay configuracion para el pais {country}")

  tipoDocumento = removeAccents(_texto(info.get('tipoDocumento'), 'info.tipoDocumento')).strip()

  mrzKey = _resolverClaveDocumento(config['mrz'], tipoDocumento)
  barcodeKey = _resolverClaveDocumento(config['barcode'], tipoDocumento)

  if mrzKey is None and barcodeKey is None:
    raise Type3PayloadError(f"tipo de documento no soportado para {country}: {tipoDocumento}")

  def _imagen(valor, nombreCampo):
    dataUrl = _texto(valor, nombreCampo)

    try:
      array = readDataURL(dataUrl)
    except Exception as e:
      raise Type3PayloadError(f"no se pudo decodificar '{nombreCampo}': {e}")

    if array is None:
      raise Type3PayloadError(f"'{nombreCampo}' no es una imagen valida")

    return array

  arrays = {
    'selfie': _imagen(info.get('foto_persona'), 'info.foto_persona'),
    'front': _imagen(info.get('anverso'), 'info.anverso'),
    'back': _imagen(info.get('reverso'), 'info.reverso')
  }

  sidesRaw = documentValidation.get('sides')

  if not isinstance(sidesRaw, dict):
    raise Type3PayloadError("falta documentValidation.sides")

  frontRaw = sidesRaw.get('front')

  if not isinstance(frontRaw, dict):
    raise Type3PayloadError("falta documentValidation.sides.front")

  backRaw = sidesRaw.get('back') or {}

  if not isinstance(backRaw, dict):
    raise Type3PayloadError("documentValidation.sides.back debe ser un objeto")

  if tipoDocumento != 'PASAPORTE' and not backRaw:
    raise Type3PayloadError("falta documentValidation.sides.back")

  def _lado(raw, nombreLado):
    return {
      'code': _texto(raw.get('code'), f'{nombreLado}.code', requerido=False),
      'country': _texto(raw.get('country'), f'{nombreLado}.country', requerido=False),
      'countryCheck': _estadoBooleano(raw.get('countryCheck')),
      'type': _texto(raw.get('type'), f'{nombreLado}.type', requerido=False),
      'typeCheck': _estadoBooleano(raw.get('typeCheck')),
      'tries': _numero(raw.get('tries'), f'{nombreLado}.tries', defecto=None, entero=True),
      'detection': _jsonSeguro(raw.get('detection'), defecto=None) if raw.get('detection') is not None else None,
      'isExpired': raw.get('isExpired')
    }

  sides = {
    'front': _lado(frontRaw, 'sides.front'),
    'back': _lado(backRaw, 'sides.back') if backRaw else {
      'code': '', 'country': '', 'countryCheck': False, 'type': '',
      'typeCheck': False, 'tries': None, 'detection': None, 'isExpired': None
    }
  }

  ocrRaw = documentValidation.get('ocr') or {}

  if not isinstance(ocrRaw, dict):
    raise Type3PayloadError("'documentValidation.ocr' debe ser un objeto")

  ocrData = ocrRaw.get('data') if isinstance(ocrRaw.get('data'), dict) else {}
  ocrPercentages = ocrRaw.get('percentage') if isinstance(ocrRaw.get('percentage'), dict) else {}

  ocr = {
    'data': {
      'name': _texto(ocrData.get('name'), 'ocr.data.name', requerido=False),
      'lastName': _texto(ocrData.get('lastName'), 'ocr.data.lastName', requerido=False),
      'ID': _texto(ocrData.get('ID'), 'ocr.data.ID', requerido=False)
    },
    'percentage': {
      'name': _numero(ocrPercentages.get('name'), 'ocr.percentage.name', 0, minimo=0, maximo=100),
      'lastName': _numero(ocrPercentages.get('lastName'), 'ocr.percentage.lastName', 0, minimo=0, maximo=100),
      'ID': _numero(ocrPercentages.get('ID'), 'ocr.percentage.ID', 0, minimo=0, maximo=100)
    }
  }

  mrzRaw = documentValidation.get('mrz') or {}

  if not isinstance(mrzRaw, dict):
    raise Type3PayloadError("'documentValidation.mrz' debe ser un objeto")

  mrzCode = mrzRaw.get('code')

  if mrzCode is not None and not isinstance(mrzCode, str):
    mrzCode = str(mrzCode)

  mrzData = mrzRaw.get('data') if isinstance(mrzRaw.get('data'), dict) else {}
  mrzPercentages = mrzRaw.get('percentages') if isinstance(mrzRaw.get('percentages'), dict) else {}
  extractedData = mrzRaw.get('extractedData') if isinstance(mrzRaw.get('extractedData'), dict) else {}

  mrz = {
    'code': mrzCode or '',
    'data': {
      'name': _texto(mrzData.get('name'), 'mrz.data.name', requerido=False),
      'lastName': _texto(mrzData.get('lastName'), 'mrz.data.lastName', requerido=False)
    },
    'percentages': {
      'name': _numero(mrzPercentages.get('name'), 'mrz.percentages.name', 0, minimo=0, maximo=100),
      'lastName': _numero(mrzPercentages.get('lastName'), 'mrz.percentages.lastName', 0, minimo=0, maximo=100)
    },
    'extractedData': extractedData
  }

  infoData = {
    'tipoDocumento': tipoDocumento,
    'dispositivo': _texto(info.get('dispositivo'), 'info.dispositivo', requerido=False),
    'navegador': _texto(info.get('navegador'), 'info.navegador', requerido=False),
    'ip': _texto(info.get('ip'), 'info.ip', requerido=False),
    'latitud': _texto(info.get('latitud'), 'info.latitud', requerido=False),
    'longitud': _texto(info.get('longitud'), 'info.longitud', requerido=False),
    'hora': _texto(info.get('hora'), 'info.hora', requerido=False),
    'fecha': _texto(info.get('fecha'), 'info.fecha', requerido=False)
  }

  attendance = _texto(params.get('validationAttendance'), 'params.validationAttendance', requerido=False)
  attendance = removeAccents(attendance).strip() if attendance else ''

  percentRaw = params.get('validationPercent')
  percent = None if percentRaw in (None, '') else _numero(
    percentRaw, 'params.validationPercent', minimo=0, maximo=100)

  faceTries = _numero(params.get('faceTries'), 'params.faceTries', defecto=None, entero=True)

  return {
    'idUsuario': idUsuario,
    'tipo': tipo,
    'country': country,
    'documentType': tipoDocumento,
    'signer': {
      'nombre': nombre,
      'apellido': apellido,
      'documento': documento,
      'correo': email
    },
    'info': infoData,
    'arrays': arrays,
    'liveness': {
      'movement': _texto(liveness.get('movimiento'), 'livenessTest.movimiento', requerido=False),
      'videoHash': _texto(liveness.get('videoHash'), 'livenessTest.videoHash', requerido=False)
    },
    'params': {
      'attendance': attendance,
      'percent': percent,
      'faceTries': faceTries
    },
    'sides': sides,
    'ocr': ocr,
    'mrz': mrz,
    'barcode': documentValidation.get('barcode'),
    'face': documentValidation.get('face'),
    'confidence': _numero(documentValidation.get('confidence'), 'documentValidation.confidence', 0),
    'documentFace': documentValidation.get('documentFace'),
    'times': body.get('times'),
    'config': config,
    'mrzKey': mrzKey,
    'barcodeKey': barcodeKey
  }


def _construirChecks(datos, percent, attendance, paramsSource):
  """Arma el diccionario de checks y el JSON persistido de forma determinista."""
  tipoDocumento = datos['documentType']
  config = datos['config']
  sides = datos['sides']
  ocr = datos['ocr']
  mrz = datos['mrz']

  checks = {}
  checksJSON = {}
  gates = []
  hardChecks = []

  faceCheck = _estadoBooleano(datos['face'])
  movementCheck = _estadoBooleano(datos['liveness']['movement'])
  antiSpoof = antiSpoofingTest(datos['arrays']['selfie'])

  hardChecks.extend([faceCheck, movementCheck, antiSpoof])

  checks['confidence'] = faceCheck
  checks['movement'] = movementCheck
  checks['antiSpoofing'] = antiSpoof

  checksJSON['face_validation'] = {
    'liveness_test': {
      'movement': movementCheck,
      'antiSpoofing': antiSpoof
    },
    'confidence_test': {
      'confidence': datos['confidence'],
      'value': faceCheck,
      'documentFace': datos['documentFace']
    }
  }

  front = sides['front']
  frontCountryCheck = front['countryCheck']
  frontTypeCheck = front['typeCheck']

  checks['front_country'] = frontCountryCheck
  checks['front_type'] = frontTypeCheck

  frontCheck = frontCountryCheck and frontTypeCheck
  checks['front'] = frontCheck
  hardChecks.append(frontCheck)

  checksJSON['sides_validation'] = {
    'front': {
      'correspond': frontCheck,
      'code': front['code'],
      'country': front['country'],
      'type': front['type']
    }
  }

  if tipoDocumento != 'PASAPORTE':
    back = sides['back']
    backCountryCheck = back['countryCheck']
    backTypeCheck = back['typeCheck']

    checks['back_country'] = backCountryCheck
    checks['back_type'] = backTypeCheck

    backCheck = backTypeCheck and backCountryCheck
    checks['back'] = backCheck
    hardChecks.append(backCheck)

    checks['sides_country_confidence'] = frontCountryCheck and backCountryCheck
    checks['sides_type_confidence'] = frontTypeCheck and backTypeCheck

    checksJSON['sides_validation']['back'] = {
      'correspond': backCheck,
      'code': back['code'],
      'country': back['country'],
      'type': back['type']
    }

  checksIdentidad = []

  if datos['mrzKey']:
    entradaMrz = config['mrz'].get(datos['mrzKey']) or {}

    if _aplicaConfig(entradaMrz):
      mrzOpcional = _esOpcional(entradaMrz)
      hayMrz = bool(mrz['code'].strip())

      if hayMrz:
        mrzCheck = validateMRZ(
          documentType=datos['mrzKey'],
          mrzKeys=config['mrz'],
          mrzData=mrz['code']
        )

        checks['mrz'] = mrzCheck
        checks['mrz_name'] = mrz['percentages']['name'] >= MRZ_MATCH_THRESHOLD
        checks['mrz_lastname'] = mrz['percentages']['lastName'] >= MRZ_MATCH_THRESHOLD
        checksIdentidad.append(mrzCheck)
        if tipoDocumento != 'CEDULA DE CIUDADANIA':
          hardChecks.append(mrzCheck)
        checksJSON['mrz_validation'] = _mrzJson(mrz)
      elif not mrzOpcional:
        checks['mrz'] = False
        checks['mrz_name'] = False
        checks['mrz_lastname'] = False
        checksIdentidad.append(False)
        if tipoDocumento != 'CEDULA DE CIUDADANIA':
          hardChecks.append(False)
        checksJSON['mrz_validation'] = _mrzJson(mrz)

  if datos['barcodeKey']:
    entradaBarcode = config['barcode'].get(datos['barcodeKey']) or {}

    if _aplicaConfig(entradaBarcode):
      barcodeOpcional = _esOpcional(entradaBarcode)
      barcodeRaw = datos['barcode']

      if barcodeRaw is None and not barcodeOpcional:
        checks['barcode'] = False
        checksIdentidad.append(False)
        if tipoDocumento != 'CEDULA DE CIUDADANIA':
          hardChecks.append(False)
        checksJSON['barcode_validation'] = {'barcode': barcodeRaw, 'value': False}
      elif barcodeRaw is not None:
        barcodeCheck = _estadoBooleano(barcodeRaw)
        checks['barcode'] = barcodeCheck
        checksIdentidad.append(barcodeCheck)
        if tipoDocumento != 'CEDULA DE CIUDADANIA':
          hardChecks.append(barcodeCheck)
        checksJSON['barcode_validation'] = {'barcode': barcodeRaw, 'value': barcodeCheck}

  if tipoDocumento == 'CEDULA DE CIUDADANIA' and checksIdentidad:
    gates.append(any(checksIdentidad))

  checks['ocr_name'] = ocr['percentage']['name'] >= OCR_MATCH_THRESHOLD
  checks['ocr_lastname'] = ocr['percentage']['lastName'] >= OCR_MATCH_THRESHOLD
  checks['ocr_id'] = ocr['percentage']['ID'] >= OCR_MATCH_THRESHOLD

  ocrAverage = (
    ocr['percentage']['name'] +
    ocr['percentage']['lastName'] +
    ocr['percentage']['ID']
  ) / 3

  checks['ocr_average'] = ocrAverage >= OCR_AVERAGE_THRESHOLD
  hardChecks.append(checks['ocr_average'])

  checksJSON['ocr_validation'] = {
    'data': ocr['data'],
    'percent': ocr['percentage'],
    'average': ocrAverage
  }

  boolResult, resultState, resultPercent = results(
    validatioAttendance=attendance,
    percent=percent,
    checksDict=checks
  )

  resultPercent = round(resultPercent, 2)

  # hardChecks conserva la semantica historica de `test`: rostro/liveness,
  # lados, lectores de identidad requeridos y promedio OCR. Los checks de
  # nombre/apellido siguen pesando en el porcentaje, pero no bloquean solos.
  allChecksPass = all(hardChecks) and all(gates)
  final = boolResult and allChecksPass

  if not final and attendance == 'AUTOMATICA':
    resultState = 'validación fallida'

  checksJSON['checks'] = checks
  checksJSON['results_validation'] = {
    'validation_percentage': resultPercent,
    'state': resultState,
    'percentage_passed': boolResult,
    'all_checks_passed': allChecksPass,
    'passed': final,
    'attendance': attendance,
    'threshold': percent,
    'params_source': paramsSource
  }
  checksJSON['metadata'] = {
    'country': datos['country'],
    'documentType': tipoDocumento,
    'provider': 'eFirma',
    'schemaVersion': 1
  }

  return checksJSON, faceCheck, resultState, resultPercent, final


@validation_bp.route('/type-3', methods=['POST'])
@token_required
def validate():

    inicio = time.time()

    dataSize = request.get_data()
    sizeKb = round(len(dataSize) / 1024, 2)

    try:
      datos = _leerType3(request)
    except Type3PayloadError as e:
      logs.addLog(logs.checkLogsFile(), f"type-3: payload invalido: {e}")
      return jsonify({'error': str(e)}), 400
    except Type3ServerError as e:
      logs.addLog(logs.checkLogsFile(), f"type-3: error de configuracion: {e}")
      return jsonify({'error': 'No se pudo leer la configuracion de validacion'}), 500

    idUsuario = datos['idUsuario']
    country = datos['country']
    tipoDocumento = datos['documentType']

    logs.addLog(
      logs.checkLogsFile(),
      f"type-3 {idUsuario}: inicio pais={country} tipoDocumento={tipoDocumento}"
    )

    attendance = datos['params']['attendance']
    percent = datos['params']['percent']
    faceTries = datos['params']['faceTries']
    paramsSource = 'request'
    paramsDbFields = []

    autoritativos = _paramsAutoritativos(idUsuario, country)

    if autoritativos:
      dbAttendance = removeAccents(str(autoritativos.get('attendance') or '')).strip()

      if dbAttendance in ('AUTOMATICA', 'MIXTA', 'MANUAL'):
        if attendance and attendance != dbAttendance:
          logs.addLog(
            logs.checkLogsFile(),
            f"type-3 {idUsuario}: validationAttendance del request ({attendance}) "
            f"difiere de la BD ({dbAttendance}); se usa la BD"
          )
        attendance = dbAttendance
        paramsDbFields.append('attendance')

      if autoritativos.get('percent') is not None:
        try:
          dbPercent = _numero(
            autoritativos['percent'], 'porcentaje_acierto', minimo=0, maximo=100)
        except Type3PayloadError:
          dbPercent = None

        if dbPercent is not None:
          if percent is not None and percent != dbPercent:
            logs.addLog(
              logs.checkLogsFile(),
              f"type-3 {idUsuario}: validationPercent del request ({percent}) "
              f"difiere de la BD ({dbPercent}); se usa la BD"
            )
          percent = dbPercent
          paramsDbFields.append('percent')

      if autoritativos.get('faceTries') is not None:
        faceTries = _numero(
          autoritativos['faceTries'], 'intentos_rostro', defecto=None, entero=True)

    if len(paramsDbFields) == 2:
      paramsSource = 'db'
    elif paramsDbFields:
      paramsSource = 'mixed'

    if attendance not in ('AUTOMATICA', 'MIXTA', 'MANUAL'):
      return jsonify({
        'error': "el parametro 'validationAttendance' debe ser AUTOMATICA, MIXTA o MANUAL"
      }), 400

    if percent is None:
      return jsonify({'error': "falta el parametro 'validationPercent'"}), 400

    try:
      checksJSON, faceCheck, resultState, resultPercent, final = _construirChecks(
        datos, percent, attendance, paramsSource)
    except Type3PayloadError as e:
      logs.addLog(logs.checkLogsFile(), f"type-3 {idUsuario}: payload invalido: {e}")
      return jsonify({'error': str(e)}), 400
    except Exception as e:
      logs.addLog(logs.checkLogsFile(), f"type-3 {idUsuario}: error al evaluar checks: {e}")
      return jsonify({'error': 'No se pudo evaluar la validacion'}), 500

    checksJson = json.dumps(checksJSON, ensure_ascii=False, default=_jsonDefault)
    times = _jsonSeguro(datos['times'])

    anversoBlob = cv2Blob(datos['arrays']['front'])
    fotoPersonaBlob = cv2Blob(datos['arrays']['selfie'])
    reversoBlob = cv2Blob(datos['arrays']['back'])

    columnasEvidencias = ('anverso_documento', 'reverso_documento', 'foto_usuario', 'estado_verificacion', 'tipo_documento')
    valoresEvidencias = (anversoBlob, reversoBlob, fotoPersonaBlob, '', tipoDocumento)

    columnasEvidenciasAdicionales = ('estado_verificacion', 'dispositivo', 'navegador', 'ip_publica', 'ip_privada', 'latitud', 'longitud', 'hora', 'fecha', 'validacion_nombre_ocr', 'validacion_apellido_ocr', 'validacion_documento_ocr', 'nombre_ocr', 'apellido_ocr', 'documento_ocr', 'validacion_vida', 'id_carpeta_entidad', 'id_carpeta_usuario', 'video_hash', 'proveedor_validacion', 'mrz', 'codigo_barras', 'checks_json', 'intentos_anverso', 'intentos_reverso', 'intentos_rostro', 'deteccion_anverso', 'deteccion_reverso', 'tiempos_json')

    valoresEvidenciasAdicionales = (
      resultState,
      datos['info']['dispositivo'],
      datos['info']['navegador'],
      datos['info']['ip'],
      controlador_db.obtenerIpPrivada(),
      datos['info']['latitud'],
      datos['info']['longitud'],
      datos['info']['hora'],
      datos['info']['fecha'],
      datos['ocr']['percentage']['name'],
      datos['ocr']['percentage']['lastName'],
      datos['ocr']['percentage']['ID'],
      datos['ocr']['data']['name'],
      datos['ocr']['data']['lastName'],
      datos['ocr']['data']['ID'],
      datos['liveness']['movement'],
      0,
      0,
      datos['liveness']['videoHash'] or '',
      'eFirma',
      datos['mrz']['code'] or '',
      datos['barcode'],
      checksJson,
      datos['sides']['front']['tries'],
      datos['sides']['back']['tries'],
      faceTries,
      datos['sides']['front']['detection'],
      datos['sides']['back']['detection'],
      times
    )

    columnasDocumentoUsuario = ('nombres', 'apellidos', 'numero_documento', 'tipo_documento', 'email', 'id_evidencias', 'id_evidencias_adicionales', 'id_usuario_efirma')

    callbackData = None
    callbackReady = False

    if datos['tipo'] is not None:
      try:
        callbackData = controlador_db.selectCallback(
          idUsuario,
          """SELECT ent.validacion_callback, usu.clave_api, firmador.firma_electronica_id FROM usuarios.usuarios As usu
            INNER JOIN usuarios.entidades AS ent  ON usu.entity_id = ent.entity_id
            INNER JOIN pki_firma_electronica.firma_electronica_pki AS firma ON  firma.usuario_id = usu.id
            INNER JOIN pki_firma_electronica.firmador_pki AS firmador ON firmador.firma_electronica_id = firma.id
            WHERE firmador.id = ?""",
          pais=country
        )
      except Exception as e:
        logs.addLog(logs.checkLogsFile(), f"type-3 {idUsuario}: fallo al leer callback: {e}")

      if callbackData and len(callbackData) >= 3 and callbackData[0] and callbackData[2] is not None:
        try:
          idFirma = int(callbackData[2])
          callbackReady = True
        except (TypeError, ValueError):
          logs.addLog(
            logs.checkLogsFile(),
            f"type-3 {idUsuario}: callback omitido, idFirma invalido: {callbackData[2]!r}"
          )
      else:
        logs.addLog(
          logs.checkLogsFile(),
          f"type-3 {idUsuario}: callback omitido, no hay configuracion de callback"
        )
    else:
      logs.addLog(
        logs.checkLogsFile(),
        f"type-3 {idUsuario}: parametro 'tipo' ausente, callback omitido"
      )

    try:
      ids = controlador_db.insertMultiple([
        (columnasEvidencias, 'pki_validacion.evidencias_usuario', valoresEvidencias),
        (columnasEvidenciasAdicionales, 'pki_validacion.evidencias_adicionales', valoresEvidenciasAdicionales),
        (columnasDocumentoUsuario, 'pki_validacion.documento_usuario', lambda idsPrevios: (
          datos['signer']['nombre'],
          datos['signer']['apellido'],
          datos['signer']['documento'],
          tipoDocumento,
          datos['signer']['correo'],
          idsPrevios[0],
          idsPrevios[1],
          idUsuario
        ))
      ], pais=country)
    except Exception as e:
      logs.addLog(logs.checkLogsFile(), f"type-3 {idUsuario}: fallo al guardar la validacion: {e}")
      return jsonify({'error': 'No se pudo guardar la validacion'}), 500

    if len(ids) != 3 or any(not idFila for idFila in ids):
      logs.addLog(
        logs.checkLogsFile(),
        f"type-3 {idUsuario}: ids invalidos al guardar: {ids}"
      )
      return jsonify({'error': 'No se pudo guardar la validacion'}), 500

    documentoUsuarioId = ids[2]

    try:
      controlador_db.updateBodySize((sizeKb, idUsuario), country)
    except Exception as e:
      logs.addLog(logs.checkLogsFile(), f"type-3 {idUsuario}: no se pudo actualizar el peso: {e}")

    if callbackReady:
      try:
        callbackRequest([callbackData[0], callbackData[1]], {
          'claveApi': callbackData[1],
          'estadoValidacion': resultState,
          'porcentajeValidacion': resultPercent,
          'tipoValidacion': int(datos['tipo']),
          'idFirma': idFirma,
          'idFirmador': int(idUsuario),
          'idValidacion': documentoUsuarioId,
          'nombre': datos['signer']['nombre'],
          'apellido': datos['signer']['apellido'],
          'documento': datos['signer']['documento'],
          'tipo': tipoDocumento,
          'parametrosValidacion': checksJSON,
          'enlaceFirma': f'https://honducert.firma.e-custodia.com/mostrar_validacion?idUsuario={idUsuario}'
        })
      except Exception as e:
        logs.addLog(logs.checkLogsFile(), f"type-3 {idUsuario}: fallo la callback: {e}")

    if tipoDocumento != 'PASAPORTE':
      try:
        labelsPais = datos['config']['yoloLabels']

        if labelsPais:
          sidesDetectadas, _ = detectarLadosParaRecorte(
            {'front': datos['arrays']['front'], 'back': datos['arrays']['back']},
            labelsPais,
            country
          )
          recorteResult = persistirRecortes(
            sidesDetectadas, country, int(idUsuario), RECORTES_DIR,
            contexto=f"type-3 {idUsuario}")

          if recorteResult['archivos']:
            logs.addLog(
              logs.checkLogsFile(),
              f"type-3 {idUsuario}: {len(recorteResult['archivos'])} recortes en "
              f"{os.path.join(RECORTES_DIR, country, str(idUsuario))}"
            )
      except Exception as e:
        logs.addLog(logs.checkLogsFile(), f"type-3 {idUsuario}: no se guardaron recortes: {e}")

    try:
      delete_progress(idUsuario, country=country)
    except Exception as e:
      logs.addLog(logs.checkLogsFile(), f"type-3 {idUsuario}: error al eliminar el progreso: {e}")

    logs.addLog(
      logs.checkLogsFile(),
      f"type-3 {idUsuario}: fin idValidacion={documentoUsuarioId} estado={resultState} "
      f"porcentaje={resultPercent} duracion={round(time.time() - inicio, 2)}s"
    )

    return jsonify({
      "idValidacion": documentoUsuarioId,
      "idUsuario": idUsuario,
      "coincidenciaDocumentoRostro": faceCheck,
      "estadoVerificacion": resultState
    })


@validation_bp.route('/standalone', methods=['POST'])
def standoleValidation():
  idUsuario = request.args.get('idUsuario')
  idUsuario = int(idUsuario)
  idValidacion = request.args.get('id')
  tipoValidacion = request.args.get('tipo')
  userHash = request.args.get('hash')

  nombres = request.form.get('nombres')
  apellidos = request.form.get('apellidos')
  tipoDocumento = request.form.get('tipo_documento')
  documento = request.form.get('numero_documento')

  email = request.form.get('email')

  idCarpetaEntidad = request.form.get('carpeta_entidad_prueba_vida')
  idCarpetaUsuario = request.form.get('carpeta_usuario_prueba_vida')
  movimiento = request.form.get('movement_test')

  tipoDocumento = request.form.get('tipo_documento')

  #evidencias adicionales
  ipPrivada = controlador_db.obtenerIpPrivada()
  ipPublica = request.form.get('ip')

  dispositivo = request.form.get('dispositivo')
  navegador = request.form.get('navegador')
  latitud = request.form.get('latitud')
  longitud = request.form.get('longitud')
  hora = request.form.get('hora')
  fecha = request.form.get('fecha')

  #evidencias usuario
  fotoPersona = request.form.get('foto_persona')
  anverso = request.form.get('anverso')
  reverso = request.form.get('reverso')

  frontCode = request.form.get('front_code')
  frontCountry = request.form.get('front_country')
  frontCountryCheck = request.form.get('front_country_check')
  frontType = request.form.get('front_type')
  frontTypeCheck = request.form.get('front_type_check')
  frontIsExpired = request.form.get('front_isExpired')
  frontTries = request.form.get('front_tries')
  frontTries = int(frontTries) if frontTries is not None else None

  backCode = request.form.get('back_code')
  backCountry = request.form.get('back_country')
  backCountryCheck = request.form.get('back_country_check')
  backType = request.form.get('back_type')
  backTypeCheck = request.form.get('back_type_check')
  backIsExpired = request.form.get('back_isExpired')
  backTries = request.form.get('back_tries')
  backTries = int(backTries) if backTries is not None else None

  movementTest = request.form.get('movement_test')

  #validacion del ocr
  ocrNombre = request.form.get('porcentaje_nombre_ocr')
  ocrApellido = request.form.get('porcentaje_apellido_ocr')
  ocrDocumento = request.form.get('porcentaje_documento_ocr')

  dataOCRNombre = request.form.get('nombre_ocr')
  dataOCRApellido = request.form.get('apellido_ocr')
  dataOCRDocumento = request.form.get('documento_ocr')

  if(nombres == 'NULL' or nombres == 'null' and apellidos == 'NULL' or apellidos == 'null' and documento == 'NULL' or documento == 'null'):
    nombres = dataOCRNombre
    apellidos = dataOCRApellido
    documento = dataOCRDocumento
  else:
    nombres = nombres.upper()
    apellidos = apellidos.upper()

  mrz = request.form.get('mrz')
  mrzName = request.form.get('mrz_name')
  mrzLastname = request.form.get('mrz_lastname')
  mrzNamePercent = request.form.get('mrz_name_percent')
  mrzLastnamePercent = request.form.get('mrz_lastname_percent')

  barcode = request.form.get('codigo_barras')
  videoHash =  request.form.get('video_hash')

  validationAttendance = request.form.get('validation_attendance')
  validationPercent = request.form.get('validation_percent')
  validationPercent = int(validationPercent)

  failed = request.form.get('failed')
  failedBack = request.form.get('failed_back')
  failedFront = request.form.get('failed_front')

  callback = request.form.get('callback')


  face = request.form.get('face')
  faceTries = request.form.get('face_tries')
  faceTries = int(faceTries) if faceTries is not None else None
  confidenceValue = request.form.get('confidence')
  confidenceValue = float(confidenceValue)

  country = request.form.get('country')
  countryData = controlador_db.selectData(f'''
      SELECT * FROM pki_validacion.pais as pais 
    WHERE pais.codigo = "{country}"''', ())
  
  mrzData = json.loads(countryData[3])
  barcodeData = json.loads(countryData[4])


  #leer data url
  fotoPersonaData = readDataURL(fotoPersona)
  anversoData = readDataURL(anverso)
  reversoData = readDataURL(reverso)

  # anversoOrientado, documentoValido = orientacionImagen(anversoData)
  selfie, selfieValida = orientacionImagen(fotoPersonaData)


  checkValuesDict = {}

  checkValuesJSON = {}

  faceValidation = {}

  # landmarks, confidenceValue, _ = verifyFaces(selfie, anversoOrientado)

  isIdentical = True if(face == 'OK') else False

  checkValuesDict['confidence'] = isIdentical

  movementCheck = True if(movementTest == 'OK') else False
  checkValuesDict['movement'] = movementCheck

  antiSpoof = antiSpoofingTest(selfie)
  checkValuesDict['antiSpoofing'] = antiSpoof

  test = [movementCheck, antiSpoof, isIdentical]

  

  faceValidation['liveness_test'] = {
    'movement': movementCheck,
    'antiSpoofing':  antiSpoof
  }


  faceValidation['confidence_test'] = {
    'confidence': confidenceValue,
    'value': isIdentical
  }

  # faceValidation['img1_data'] = {
  #   'faceLandmarks': landmarks['img1']
  # }

  # faceValidation['img2_data'] = {
  #   'faceLandmarks': landmarks['img2']
  # }

  checkValuesJSON['face_validation'] = faceValidation

  checkValuesJSON['mrz_validation'] = {
    'code': mrz,
    'data': {
      'name': mrzName,
      'lastName': mrzLastname
    },
    'percentage':{
      'name': mrzNamePercent,
      'lastName': mrzLastnamePercent
    }
  }

  checkValuesJSON['barcode_validation'] = {
    'barcode': barcode
  }

  mrzNameCheck = True if(int(mrzNamePercent) >= 75) else False
  checkValuesDict['mrz_name'] = mrzNameCheck

  mrzLastnameCheck = True if(int(mrzLastnamePercent) >= 75) else False
  checkValuesDict['mrz_lastname'] = mrzLastnameCheck

  fCountryCheck = True if(frontCountryCheck == 'OK') else False
  checkValuesDict['front_country'] = fCountryCheck

  fTypeCheck = True if(frontTypeCheck == 'OK') else False
  checkValuesDict['front_type'] = fTypeCheck

  fIsExpired = True if(frontIsExpired == 'OK') else False
  checkValuesDict['front_isExpired'] = fIsExpired
  frontCheck = all([fCountryCheck, fTypeCheck, fIsExpired])

  # frontCheck = all([fCountryCheck, fTypeCheck])
  checkValuesDict['front'] = frontCheck

  checkValuesJSON['sides_validation'] = {
    'front': {
      'correspond': frontCheck,
      'code': frontCode,
      'country': frontCountry,
      'type': frontType,
      'isExpired': not fIsExpired
    }
  }

  test.append(frontCheck)

  if(tipoDocumento != 'Pasaporte'):

    bCountryCheck = True if(backCountryCheck == 'OK') else False
    checkValuesDict['back_country'] = bCountryCheck

    bTypeCheck = True if(backTypeCheck == 'OK') else False
    checkValuesDict['back_type'] = bTypeCheck

    # bIsExpired = True if(backIsExpired == 'OK') else False
    # checkValuesDict['back_isExpired'] = bIsExpired
    # backCheck = all([bTypeCheck,bCountryCheck, bIsExpired])

    backCheck = all([bTypeCheck,bCountryCheck])
    checkValuesDict['back'] = backCheck

    checkValuesDict['sides_country_confidence'] = True if(frontCountry == backCountry) else False
    
    checkValuesDict['sides_type_confidence'] = True if(frontTypeCheck == backTypeCheck) else False

    # checkValuesDict['both_sides_isExpired'] = all([fIsExpired, bIsExpired])

    checkValuesJSON['sides_validation']['back'] = {
      'correspond': backCheck,
      'code': backCode,
      'country': backCountry,
      'type': backType,
      # 'isExpired': not bIsExpired
    }

    test.append(backCheck)

  checkHasMRZ = hasMRZ(documentType=tipoDocumento, mrzData=mrzData)
  if(checkHasMRZ):
    mrzCheck = validateMRZ(documentType=tipoDocumento,mrzKeys=mrzData, mrzData=mrz)
    checkValuesDict['mrz'] = mrzCheck
    test.append(mrzCheck)

  checkHasBarcode = hasBarcode(documentType=tipoDocumento, barcodeData=barcodeData)
  if(checkHasBarcode):
    barcodeCheck = True if(barcode == 'OK') else False
    checkValuesDict['barcode'] = barcodeCheck
    if(tipoDocumento != "CEDULA DIGITAL"):
      test.append(barcodeCheck)

  ocrNameCheck = True if(int(ocrNombre) >= 50) else False
  checkValuesDict['ocr_name'] = ocrNameCheck
  ocrLastNameCheck = True if(int(ocrApellido) >= 50) else False
  checkValuesDict['ocr_lastname'] = ocrLastNameCheck
  ocrIDCheck = True if(int(ocrDocumento) >= 50) else False
  checkValuesDict['ocr_id'] = ocrIDCheck

  ocrTotal = int(ocrNombre) + int(ocrApellido) + int(ocrDocumento)
  average = ocrTotal / 3
  ocrAverageCheck = True if(int(average) >= 51) else False
  test.append(ocrAverageCheck)
  checkValuesDict['ocr_average'] = ocrAverageCheck

  ocrValidation = {
    'data': {
      'name': dataOCRNombre,
      'lastName': dataOCRApellido,
      'ID': dataOCRDocumento,
    },
    'percent': {
      'name':ocrNombre,
      'lastName':ocrApellido,
      'ID':ocrDocumento
    },
    'average': average
  }

  checkValuesJSON['ocr_validation'] = ocrValidation

  boolResult, resultState, resultPercent = results(validatioAttendance=validationAttendance, percent=validationPercent, checksDict=checkValuesDict)

  print(resultPercent, resultState)

  checkValuesJSON['checks'] = checkValuesDict

  checkValuesJSON['results_validation'] = {
    'validation_percentage': resultPercent
  }

  test = all(test)

  final = all([test,boolResult])

  if(not final and validationAttendance == 'AUTOMATICA'):
    resultState = 'validación fallida'
  
  if(failed == 'OK'):

    resultState = 'validación fallida'
    
    if(failedBack == '!OK'):
      resultState += ' el anverso no es válido'
    if(failedFront == '!OK'):
      resultState += ' el reverso no es válido'

  checkValuesJson = json.dumps(checkValuesJSON)

  #compresiones

  anversoOrientado = cv2Blob(anversoData)
  fotoPersonaBlob = cv2Blob(selfie)
  reversoBlob = cv2Blob(reversoData)

  #tabla evidencias 
  columnasEvidencias = ('anverso_documento', 'reverso_documento', 'foto_usuario', 'estado_verificacion', 'tipo_documento')
  tablaEvidencias = 'pki_validacion.evidencias_usuario'
  valoresEvidencias = (anversoOrientado, reversoBlob, fotoPersonaBlob, '', '')
  idEvidenciasUsuario = controlador_db.insertTabla(columnasEvidencias, tablaEvidencias, valoresEvidencias)

  columnasEvidenciasAdicionales = ('estado_verificacion', 'dispositivo', 'navegador', 'ip_publica', 'ip_privada', 'latitud', 'longitud', 'hora', 'fecha', 'validacion_nombre_ocr', 'validacion_apellido_ocr', 'validacion_documento_ocr', 'nombre_ocr', 'apellido_ocr', 'documento_ocr', 'validacion_vida', 'id_carpeta_entidad', 'id_carpeta_usuario', 'video_hash', 'proveedor_validacion', 'mrz', 'codigo_barras', 'checks_json', 'intentos_anverso', 'intentos_reverso', 'intentos_rostro', 'deteccion_anverso', 'deteccion_reverso', 'tiempos_json')
  tablaEvidenciasAdicionales = 'pki_validacion.evidencias_adicionales'
  valoresEvidenciasAdicionales = (resultState, dispositivo, navegador, ipPublica, ipPrivada, latitud, longitud, hora,fecha, ocrNombre, ocrApellido, ocrDocumento, dataOCRNombre, dataOCRApellido, dataOCRDocumento, movimiento, idCarpetaEntidad, idCarpetaUsuario , videoHash,'eFirma', mrz, barcode, checkValuesJson, frontTries, backTries, faceTries, None, None, None)
  idEvidenciasAdicionales = controlador_db.insertTabla(columnasEvidenciasAdicionales, tablaEvidenciasAdicionales, valoresEvidenciasAdicionales)

  #aqui debemos actualizar los indices y el tipo documento

  documentoUsuarioColumns = ('nombres', 'apellidos', 'numero_documento', 'tipo_documento', 'email', 'id_evidencias', 'id_evidencias_adicionales', 'id_usuario', 'tipo_validacion')
  documentoValues = (nombres, apellidos, documento, tipoDocumento, email, idEvidenciasUsuario, idEvidenciasAdicionales, userHash, tipoValidacion)
  documentoUsuarioId = controlador_db.insertTabla(documentoUsuarioColumns, 'pki_validacion.documento_usuario', documentoValues)

  callbackData =  controlador_db.selectCallback(idUsuario, 'SELECT usu.clave_api FROM usuarios.usuarios as usu WHERE usu.id = ?')

  #
  callbackRequest([callback, callbackData[0]], {
    'claveApi':callbackData[0],
    'estadoValidacion': resultState,
    'porcentajeValidacion': resultPercent,
    'tipoValidacion': int(tipoValidacion),
    'idUsuario': int(idUsuario),
    'idValidacion': documentoUsuarioId,
    'parametrosValidacion': checkValuesJSON,
    'enlaceValidacion': f'https://honducert.firma.e-custodia.com/resultado_validacion?hash={userHash}'
  })

  return jsonify({"idValidacion":documentoUsuarioId, "idUsuario":idUsuario, "coincidenciaDocumentoRostro":isIdentical, "estadoVerificacion":resultState})


@validation_bp.route('/revalidacion', methods=['POST'])
def revalidacion():

  length = request.headers.get('Content-Length')

  reqBody = request.get_json()

  checkValuesDict = {}

  documentType = reqBody['documentType']

  validationPercent = reqBody['validationPercent'] if (reqBody['validationPercent'] is not None) else 60

  front = reqBody['front']
  face = front['face']
  faceDetected = front['faceDetected']
# falta antispoofing
  ocr = front['ocr']
  test = [face, faceDetected]

  checkValuesDict['confidence'] = face
  checkValuesDict['faceDetected'] = faceDetected

  ocrPercentages = ocr['percentage']
  idPercentage = True if int(ocrPercentages['ID']) >= 50 else False
  checkValuesDict['ocrID'] =idPercentage
  namePercentage = True if int(ocrPercentages['name']) >= 50 else False
  checkValuesDict['ocrName'] = namePercentage
  lastnamePercentage = True if int(ocrPercentages['lastName']) >= 50 else False
  checkValuesDict['ocrLastname'] = lastnamePercentage

  ocrTotal = int(ocrPercentages['ID']) + int(ocrPercentages['name']) + int(ocrPercentages['lastName'])
  average = ocrTotal / 3
  print(average)
  ocrAverageCheck = True if(int(average) >= 51) else False
  # test.append(ocrAverageCheck)
  checkValuesDict['ocrAverage'] = ocrAverageCheck

  frontIsValid = front['validSide']

  frontBarcode = front['barcode']
  if(frontBarcode is not None):
    checkValuesDict['barcode'] = frontBarcode
    test.append(frontBarcode)
  
  frontMrz = front['mrz']
  if(frontMrz['code'] is not None):
    mrzName = True if(int(frontMrz['percentages']['name']) >= 75) else False
    checkValuesDict['mrzName'] = mrzName

    mrzLastname = True if(int(frontMrz['percentages']['lastName']) >= 75) else False
    checkValuesDict['mrzLastname'] = mrzLastname

  frontType = front['document']['typeCheck']
  checkValuesDict['frontType'] = frontType

  frontCountry = front['document']['countryCheck']
  checkValuesDict['frontCountry'] = frontCountry

  checkValuesDict['frontIsValid'] = frontIsValid

  frontCheck = all([frontType, frontCountry])

  test.append(frontCheck)

  checkValuesDict['front'] = frontCheck


  if(documentType != 'PASAPORTE'):
    back = reqBody['back']
    print("reverso",back)
    backIsValid = back['validSide']

    bothSide = [frontIsValid, backIsValid]

    backBarcode = back['barcode']
    if(backBarcode is not None):
      checkValuesDict['barcode'] = backBarcode
      test.append(backBarcode)
    
    backMrz = back['mrz']
    if(backMrz['code'] is not None):
      mrzName = True if(int(backMrz['percentages']['name']) >= 75) else False
      checkValuesDict['mrzName'] = mrzName

      mrzLastname = True if(int(backMrz['percentages']['lastName']) >= 75) else False
      checkValuesDict['mrzLastname'] = mrzLastname

    backType = back['document']['typeCheck']
    checkValuesDict['backType'] = backType

    backCountry = back['document']['countryCheck']
    checkValuesDict['backCountry'] = backCountry

    checkValuesDict['backIsValid'] = backIsValid

    backCheck = all([backType, backCountry])

    checkValuesDict['back'] = backCheck

    validBothSide = all(bothSide)

    checkValuesDict['bothSidesValid'] = validBothSide

    checkValuesDict['sidesCountryConfidence'] = True if(frontCountry  and backCountry) else False
    
    checkValuesDict['sidesTypeConfidence'] = True if(frontType and backType) else False

    test.append(backCheck)

  boolResult, resultState, resultPercent = results(validatioAttendance='AUTOMATICA', percent=validationPercent, checksDict=checkValuesDict)

  test = all(test)

  final = all([test,boolResult])

  checkValuesDict['percent'] = resultPercent

  if(not final):
    resultState = 'validación fallida'

  return jsonify({"state": resultState, "checkValues":checkValuesDict})

def roisDeDeteccion(results):
  """
  Convierte la salida de document_detection.detection al contrato de
  POST /document/detection: {"label", "crop": [[y1, y2], [x1, x2]]}
  -> [{"etiqueta": str, "recorte": {"left", "right", "top", "bottom"}}, ...]
  """
  rois = []

  for result in results or []:
    crop = result.get('crop') or []
    if len(crop) < 2:
      continue

    (y1, y2), (x1, x2) = crop[0], crop[1]

    rois.append({
      "etiqueta": result.get('label', 'desconocido'),
      "recorte": {
        "left": int(x1),
        "right": int(x2),
        "top": int(y1),
        "bottom": int(y2)
      }
    })

  return rois


def persistirRecortes(sides, country, signerId, outputDir, padding=0.0, contexto=""):
  """
  Recorta y persiste en disco las ROIs ya detectadas de cada lado del documento.

  Los bounding boxes son absolutos respecto a la imagen ORIGINAL de cada lado, que
  debe llegar decodificada en sides[lado]['array']. Aplicarlos sobre un recorte
  previo produce recortes doblemente recortados.

  Args:
    sides: {"front": {"coords": {...}, "array": ndarray}, "back": {...}}
      'coords' usa el contrato de /document/detection. Si no trae 'recortes' (por
      ejemplo el short-circuit de PASAPORTE) el lado simplemente se omite.
    country: codigo de pais, primer nivel de la ruta.
    signerId: id del firmador, segundo nivel de la ruta.
    outputDir: raiz de almacenamiento.
    padding: margen proporcional alrededor de cada bbox.
    contexto: prefijo para las lineas de log.
  Returns:
    dict con el manifiesto por lado y la lista de archivos escritos.
  """
  logsPath = logs.checkLogsFile()
  resumen = {}
  archivos = []
  prefix = f"{contexto} " if contexto else ""

  for side in ('front', 'back'):
    lado = sides.get(side) or {}
    coords = lado.get('coords')
    recortes = coords.get('recortes', []) if isinstance(coords, dict) else []

    detalle = []
    guardados = []

    if recortes:
      guardados = saveYoloCrops(
        image=lado.get('array'),
        recortes=recortes,
        country=country,
        signerId=signerId,
        side=side,
        outputDir=outputDir,
        padding=padding
      )

      # saveYoloCrops omite los bboxes degenerados, asi que se empareja por indice
      # solo cuando la cantidad coincide.
      if len(guardados) == len(recortes):
        detalle = [{"etiqueta": r["etiqueta"], "recorte": r["recorte"],
                    "archivo": os.path.basename(p), "ruta": p}
                   for r, p in zip(recortes, guardados)]
      else:
        detalle = [{"archivo": os.path.basename(p), "ruta": p} for p in guardados]

    imagen = lado.get('array')
    dimensiones = {"ancho": int(imagen.shape[1]), "alto": int(imagen.shape[0])} if imagen is not None else None

    resumen[side] = {
      "dimensiones": dimensiones,
      "roisDetectadas": len(recortes),
      "recortesGuardados": len(guardados),
      "rois": detalle
    }

    archivos.extend(guardados)

    if guardados:
      logs.addLog(logsPath, f"{prefix}firmador {signerId} {side}: {len(guardados)} recortes en {os.path.dirname(guardados[0])}")

  if resumen['front']['roisDetectadas'] != resumen['front']['recortesGuardados'] or \
     resumen['back']['roisDetectadas'] != resumen['back']['recortesGuardados']:
    logs.addLog(logsPath, f"{prefix}firmador {signerId}: ROIs detectadas y recortes guardados no coinciden "
                          f"(front {resumen['front']['roisDetectadas']}/{resumen['front']['recortesGuardados']}, "
                          f"back {resumen['back']['roisDetectadas']}/{resumen['back']['recortesGuardados']})")

  return {"lados": resumen, "archivos": archivos}


def detectarLadosParaRecorte(arrays, yoloLabels, country):
  """
  Corre la deteccion YOLO en proceso sobre cada lado ya decodificado y arma la
  estructura 'sides' que espera persistirRecortes. Unico camino de deteccion ->
  coordenadas que comparten type-3, test-recortes y cualquier futuro consumidor.

  Args:
    arrays: {'front': ndarray|None, 'back': ndarray|None}.
    yoloLabels: etiquetas del modelo para el pais (lista de str).
    country: clave de documentDetection, en mayusculas.
  Returns:
    (sides, errores): sides[lado]= {'array', 'coords': {'recortes': [...]}} para
    los lados con array; errores[lado]= mensaje si la deteccion fallo.
  """
  sides = {'front': {}, 'back': {}}
  errores = {}

  for side, array in arrays.items():
    if array is None:
      continue

    sides[side]['array'] = array

    try:
      results = document_detection.detection(array, yoloLabels, country)
    except Exception as e:
      errores[side] = f"fallo la deteccion YOLO: {e}"
      continue

    sides[side]['coords'] = {'recortes': roisDeDeteccion(results)}

  return sides, errores


@validation_bp.route('/process-revalidation', methods=['POST'])
def process_revalidation():

    initTime = time.time()
    baseRoute = 'http://desarrollo.e-custodia.com'
    ocrUrl = f"{baseRoute}/validacion-ocr-back"
    validateUrl = f"{baseRoute}/validacion-back"

    api_key = request.headers.get('X-Api-Key')
    password = 'me+15%,gc}FV-9ND(;(Rr'

    if api_key != password:
      return jsonify({"error": "No autorizado"}), 401
    
    entityId = request.args.get('id_entidad', type=int)

    # obtener ultima validacion

    queryLastVal = f'''
      SELECT regis.id_recortes FROM pki_validacion.revalidacion_registro AS regis
WHERE regis.id_entidad = {entityId}
ORDER BY regis.id_firmador DESC
LIMIT 1 
''' 


    lastIndex =  controlador_db.selectData(queryLastVal, ())
    if(lastIndex is not None):
      lastIndex = lastIndex[0]

    # Obtener parámetros de la query
    revalidationBatch = request.args.get('lote_validacion', default=1, type=int)
    queryValidation = f'''
      SELECT docu.nombres, docu.apellidos, docu.numero_documento, docu.tipo_documento, docu.id_usuario_efirma, docu.id, docu.id_evidencias, pais.codigo, pais.yolo_labels, ent.porcentaje_acierto, evi_ad.estado_verificacion
      FROM pki_validacion.documento_usuario AS docu 
      INNER JOIN pki_validacion.evidencias_adicionales AS evi_ad ON evi_ad.id = docu.id_evidencias_adicionales
      INNER JOIN pki_validacion.evidencias_usuario AS evi ON evi.id = docu.id_evidencias
      INNER JOIN pki_firma_electronica.firmador_pki AS firmador ON firmador.id = docu.id_usuario_efirma
      INNER JOIN pki_firma_electronica.firma_electronica_pki AS firma ON firma.id = firmador.firma_electronica_id
      INNER JOIN usuarios.usuarios AS usu ON usu.id = firma.usuario_id
      INNER JOIN usuarios.entidades AS ent ON usu.entity_id = ent.entity_id
      INNER JOIN pki_validacion.pais AS pais ON pais.codigo = usu.pais
      WHERE ent.entity_id = {entityId} {'AND docu.id > {}'.format(lastIndex) if lastIndex is not None else ''} LIMIT {revalidationBatch}
'''

    if not entityId:
        return jsonify({"error": "El parámetro 'id_entidad' es requerido"}), 400

    validations = controlador_db.selectValidations(queryValidation, ())

    results_list = []
    for validation in validations:


      name = validation[0]
      lastname = validation[1]
      documentNumber = validation[2]
      documentType = removeAccents(validation[3])
      signerId = validation[4]
      id = validation[5]
      idEvidence = validation[6]
      country = validation[7]
      yoloLabels = validation[8]
      validationPercent = validation[9]
      originalState = validation[10]
      
      time.sleep(60)

      evidence = controlador_db.selectData(f'''SELECT evi.foto_usuario, evi.anverso_documento, evi.reverso_documento FROM pki_validacion.evidencias_usuario AS evi WHERE evi.id = {idEvidence}''', ())

      # print(evidence)
      # return 'asdasd'

      def convert_to_base64(blob):
        return f"data:image/jpeg;base64,{base64.b64encode(blob).decode('utf-8')}"

      selfieImage = convert_to_base64(evidence[0])
      frontImage = convert_to_base64(evidence[1])
      backImage = convert_to_base64(evidence[2])

      sides = {"front": {}, "back": {}}
      def getOrientation(image, side):
          response = requests.post(f"{ocrUrl}/rotate", json={"image":image})
          data = json.loads(response.text)
          sides[side]['textAngle'] = data['textAngle']

      getOrientation(frontImage, 'front')
      getOrientation(backImage, 'back')

      ocr = {}

      def getLabelCrop(image, country, side):
        # `all=true` devuelve todas las ROIs detectadas, no solo documento y FOTO,
        # para poder persistir despues los recortes de cada campo del documento.
        response = requests.post(f"{validateUrl}/document/detection?all=true", json={"image":image, "country": country})
        sides[side]['coords'] = json.loads(response.text)
        sides[side]['image'] = image
        # Los bounding boxes son absolutos respecto a la imagen original, por lo que
        # hay que conservarla decodificada para recortar sobre ella.
        sides[side]['array'] = readDataURL(image)


      getLabelCrop(frontImage, country, 'front')
      getLabelCrop(backImage, country, 'back')

      def ocr_request(image, coords, noOCRLabels, side):
        response = requests.post(f"{ocrUrl}/yolo-ocr", json={"image": image, "labels": coords, 'noOcrLabels': noOCRLabels})
        sides[side]['ocr'] = json.loads(response.text)
        ocr[side] = json.loads(response.text)

      ocr_request(frontImage, sides['front']['coords'], '', 'front')
      ocr_request(backImage, sides['back']['coords'], '', 'back')

      documentValidation = {'front': {}, 'back': {}}

      types = {
        'HND': ['DNI', 'PASAPORTE'],
        'COL': ['CEDULA DE CIUDADANIA', 'CEDULA DE EXTRANJERIA', 'PASAPORTE']
      }

      if country in types:
        if documentType not in types[country]:
          print(f"Tipo de documento '{documentType}' no corresponde al país '{country}'. Se omite la validación para id {id}.")
          continue
      else:
        print(f"No hay tipos de documento configurados para el país '{country}'. Se omite la validación para id {id}.")
        continue

      documentDataStore = {'front': {}, 'back': {}}

      for key in sides:
        side = "anverso" if key == 'front' else "reverso"
        payload = {
          "imagenPersona": selfieImage,
          "imagen": sides[key]['image'],
          "nombre": name,
          "apellido": lastname,
          "documento": documentNumber,
          "tipoDocumento": documentType,
          "ocr": sides[key]['ocr'],
          "ladoDocumento": side,
          "tries": 0,
          "country": country,
          # "textAngle": sides[key]['ocr']['textAngle']
          "textAngle": 0
        }
        response = requests.post(f"{validateUrl}/document/validate?side={side}", json=payload)
        responseJson = json.loads(response.text)
        documentValidation[key] = responseJson
        responseJsonCopy = responseJson.copy()
        if 'image' in responseJsonCopy:
          del responseJsonCopy['image']
        documentDataStore[key] = responseJsonCopy

      response = requests.post(f"{validateUrl}/validation/revalidacion", json={
        "front": documentValidation['front'],
        "back": documentValidation['back'],
        "validationPercent": validationPercent,
        "documentType": documentType
      })

      resJson = json.loads(response.text)
      state = resJson['state']
      checkValues = resJson['checkValues']
      checkValues['documentValidation'] = documentDataStore

      # Recortes: se reaprovechan las coordenadas ya obtenidas en getLabelCrop,
      # que se calcularon sobre la imagen original de cada lado. Antes se volvia a
      # detectar sobre documentValidation['image'], que ya es un recorte del
      # documento, produciendo recortes doblemente recortados.
      recorteResult = persistirRecortes(sides, country, signerId, RECORTES_DIR,
                                        contexto=f"revalidacion {id}")
      recortesGuardados = len(recorteResult['archivos'])

      columns = ('revalidacion_registro.revalidacion', 'revalidacion_registro.id_recortes', 'revalidacion_registro.estado', 'revalidacion_registro.id_entidad', 'estado_original', 'id_firmador', 'ocr_yolo')
      table = 'pki_validacion.revalidacion_registro'
      revalidacion_value = json.dumps(checkValues, ensure_ascii=False)
      ocrValue = json.dumps(ocr, ensure_ascii=False)
      id_recortes_value = id
      estado_value = state
      values = (revalidacion_value, id_recortes_value, estado_value, entityId, originalState, signerId, ocrValue)
      controlador_db.insertTabla(columns, table, values)
      logs.addLog(logs.checkLogsFile(), f"finalizada revalidacion id: {id}")
      results_list.append({"id": id, "estado": state, "recortes": recortesGuardados, "pais": country, "idFirmador": signerId})

      endTime = time.time()
      print(f"Tiempo transcurrido para la revalidación id {id}: {endTime - initTime:.2f} segundos")

    return jsonify({"procesados": len(results_list), "resultados": results_list, "directorioRecortes": RECORTES_DIR})


def _readTestRecortesBody():
  """
  Normaliza el cuerpo de POST /validation/test-recortes.

  Acepta dos formatos en el mismo handler:
    - application/json: subconjunto de type-3 (info.anverso / info.reverso,
      signInfo.pais). Es lo que manda el front.
    - multipart/form-data: anverso y reverso como ficheros, mas los campos de
      texto. Es lo comodo desde Postman o curl.

  Returns:
    dict con 'pais', 'idUsuario', 'idFirmador' e 'imagenes' {lado: dataURL|None}.
  Raises:
    ValueError con mensaje legible para el cliente.
  """
  imagenes = {'front': None, 'back': None}
  campos = {}

  contentType = (request.content_type or '').lower()

  if contentType.startswith('multipart/form-data'):
    campos = request.form.to_dict()
    for lado, key in (('front', 'anverso'), ('back', 'reverso')):
      archivo = request.files.get(key)
      if archivo is not None and archivo.filename:
        # Se reenvuelve como data URL para reutilizar readDataURL y no duplicar
        # la decodificacion CV.
        bytesImagen = archivo.read()
        if not bytesImagen:
          raise ValueError(f"el archivo '{key}' llego vacio")
        imagenes[lado] = f"data:image/jpeg;base64,{base64.b64encode(bytesImagen).decode('utf-8')}"

  else:
    data = request.get_json(silent=True)

    if not isinstance(data, dict):
      raise ValueError("el cuerpo debe ser un JSON valido o multipart/form-data")

    campos = data

    info = data.get('info') or {}
    signInfo = data.get('signInfo') or {}

    if not isinstance(info, dict) or not isinstance(signInfo, dict):
      raise ValueError("'info' y 'signInfo' deben ser objetos")

    for lado, key in (('front', 'anverso'), ('back', 'reverso')):
      valor = info.get(key)
      if valor:
        imagenes[lado] = valor

    # signInfo.pais es el que usa type-3; se acepta 'pais' plano como atajo.
    if not campos.get('pais') and signInfo.get('pais'):
      campos = dict(campos, pais=signInfo['pais'])

  def _entero(valor, nombre, porDefecto):
    if valor is None or valor == '':
      return porDefecto
    try:
      return int(valor)
    except (TypeError, ValueError):
      raise ValueError(f"'{nombre}' debe ser un entero, se recibio {valor!r}")

  paddingBruto = request.args.get('padding', campos.get('padding'))

  try:
    padding = float(paddingBruto) if paddingBruto not in (None, '') else 0.0
  except (TypeError, ValueError):
    raise ValueError(f"'padding' debe ser numerico, se recibio {paddingBruto!r}")

  if not 0.0 <= padding < 1.0:
    raise ValueError("'padding' debe estar en el rango [0, 1)")

  idUsuario = _entero(request.args.get('idUsuario', campos.get('idUsuario')), 'idUsuario', 0)
  # El firmador es el segundo nivel de la ruta; si no viene se cae al idUsuario
  # para que una llamada de prueba no necesite dos identificadores.
  idFirmador = _entero(request.args.get('idFirmador', campos.get('idFirmador')), 'idFirmador', idUsuario)

  return {
    'pais': (request.args.get('pais') or campos.get('pais') or '').strip().upper(),
    'idUsuario': idUsuario,
    'idFirmador': idFirmador,
    'padding': padding,
    'imagenes': imagenes
  }


@validation_bp.route('/test-recortes', methods=['POST'])
def testRecortes():
  """
  Ruta auxiliar para probar el recorte YOLO de un solo firmador.

  Recibe el pais, los ids y las imagenes en el cuerpo con la misma forma que
  POST /validation/type-3 (info.anverso / info.reverso, signInfo.pais), o bien
  multipart/form-data con los ficheros, y persiste los recortes en el mismo
  RECORTES_DIR que usa el lote.

  Sin autenticacion, por decision explicita. Al no estar protegida y disparar
  inferencia YOLO escribiendo en disco, conviene no exponerla fuera de la red
  interna.

  La deteccion se ejecuta en proceso con document_detection.detection(), no por
  HTTP contra /document/detection: esa ruta exige token y llamarla exigiria
  fabricar un JWT para hablar consigo mismo. El resultado es identico, misma
  funcion y mismo modelo cacheado.
  """
  initTime = time.time()

  try:
    params = _readTestRecortesBody()
  except ValueError as e:
    return jsonify({"ok": False, "error": str(e)}), 400

  country = params['pais']

  if not country:
    return jsonify({"ok": False, "error": "falta el pais (signInfo.pais o el parametro pais)"}), 400

  if country not in document_detection.documentDetection:
    return jsonify({"ok": False,
                    "error": f"pais no soportado: {country}",
                    "paisesSoportados": sorted(document_detection.documentDetection.keys())}), 400

  if not any(params['imagenes'].values()):
    return jsonify({"ok": False, "error": "se requiere al menos una imagen: info.anverso o info.reverso"}), 400

  countryData = controlador_db.selectData(
    'SELECT yolo_labels FROM pki_validacion.pais as pais WHERE pais.codigo = %s', (country,))

  if not countryData:
    return jsonify({"ok": False, "error": f"no hay yolo_labels configurados para {country}"}), 400

  yoloLabels = [label.strip() for label in str(countryData[0]).upper().split(',') if label.strip()]

  arrays = {'front': None, 'back': None}
  errores = {}

  for side, imagen in params['imagenes'].items():
    if not imagen:
      continue

    try:
      array = readDataURL(imagen)
    except Exception as e:
      errores[side] = f"no se pudo decodificar la imagen: {e}"
      continue

    if array is None:
      errores[side] = "la imagen no se pudo decodificar a un array de OpenCV"
      continue

    arrays[side] = array

  if not any(a is not None for a in arrays.values()):
    return jsonify({"ok": False,
                    "error": "ninguna imagen pudo procesarse",
                    "detalle": errores}), 400

  sides, erroresDetectados = detectarLadosParaRecorte(arrays, yoloLabels, country)
  errores.update(erroresDetectados)

  if not any(side.get('array') is not None for side in sides.values()):
    return jsonify({"ok": False,
                    "error": "ninguna imagen pudo procesarse",
                    "detalle": errores}), 400

  recorteResult = persistirRecortes(sides, country, params['idFirmador'], RECORTES_DIR,
                                   padding=params['padding'],
                                   contexto=f"test-recortes {params['idUsuario']}")

  tiempoMs = int((time.time() - initTime) * 1000)

  return jsonify({
    "ok": True,
    "pais": country,
    "idUsuario": params['idUsuario'],
    "idFirmador": params['idFirmador'],
    "modelo": document_detection.documentDetection[country]['modelPath'],
    "directorio": os.path.join(RECORTES_DIR, country, str(params['idFirmador'])),
    "tiempoMs": tiempoMs,
    "lados": recorteResult['lados'],
    "archivos": recorteResult['archivos'],
    "totalRecortes": len(recorteResult['archivos']),
    **({"errores": errores} if errores else {})
  }), 200
