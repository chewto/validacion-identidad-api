
from utilities.token_utils import token_required
from utilities.ws_server import notify_progress
import io
import json
from PIL import Image
from flask import Blueprint, request, jsonify
import numpy as np
from document_detection import detectDocument, searchDocumentSelfie, validateDocument, yoloTesting
from utilities.formatter import _formatDocumentNumber
from lector_codigo import barcodeReader, barcodeSide, barcodereaderPath, rotateBarcode, extractCountry
from utilities.logs import addLog, checkLogsFile
from utilities.name_search import searchId, searchName
from ocr import comparacionOCR, validacionOCR, validarLadoDocumento, validateDocumentCountry, validateDocumentType, preprocessing
import ocr_engine
from mrz import MRZSide, aplicar_filtro_sharp, extractMRZ, mrzInfo, comparisonMRZInfo, validateMrz
from expiry import expiryDateOCR, hasExpiryDate
from reconocimiento import extractFaces, getFrames, orientacionImagen, recognize, verifyFaces, frame_to_dataurl
from utilities.request_parser import _parse_request
from utilities.utilidades import readDataURL, textNormalize, imageToDataURL, fileCv2, orientation, rotateImage
from utilities.check_result import (
  testingCountry,
  testingType,
  results,
  OCR_MATCH_THRESHOLD,
  MRZ_MATCH_THRESHOLD,
  hasReadableOcr,
  isValidMrz,
  evaluateField,
)
import time
import request.controlador_db as controlador_db
import cv2

ocr_bp = Blueprint('ocr', __name__, url_prefix='/ocr')


def _normalizar_ocr(ocr):
    """Normaliza el OCR recibido del cliente a una lista de lineas."""
    if not ocr:
        return []
    if isinstance(ocr, str):
        return [linea for linea in ocr.split(',') if linea]
    if isinstance(ocr, (list, tuple)):
        return [str(linea) for linea in ocr if linea is not None]
    return []


def _resolver_ocr(documento, ocr, text_angle):
    """Devuelve ``(lineas, angulo, origen)``.

    - Si el cliente manda OCR, se respeta tal cual (compatibilidad).
    - Si no, se calcula localmente con PaddleOCR sobre la imagen original.
    - Si el motor falla, se devuelve lo que haya y se loguea; el flujo sigue
      igual que cuando fallaba la llamada al microservicio externo.
    """
    lineas = _normalizar_ocr(ocr)
    angulo = text_angle

    if lineas:
        return lineas, angulo, 'request'

    try:
        extraido = ocr_engine.extract_text(documento)
        lineas = _normalizar_ocr(extraido.get('ocr'))
        if angulo in (None, ''):
            angulo = extraido.get('textAngle', 0)
        return lineas, angulo, 'local'
    except Exception as e:
        print(f'[ocr] No se pudo extraer OCR local: {e}')
        return lineas, angulo, 'error'


def _decode_imagen_ocr(req, testing):
    """Decodifica la imagen de las rutas de extraccion OCR.

    Acepta ``multipart/form-data`` (``image``) con ``?testing=true`` o JSON con
    ``{"image": dataURL}``, igual que el microservicio original.
    """
    if testing:
        archivo = req.files.get('image')
        if archivo is None:
            raise ValueError("Falta el archivo 'image' en el form-data.")
        imagen = fileCv2(archivo)
    else:
        body = req.get_json(silent=True) or {}
        data_url = body.get('image')
        if not data_url:
            raise ValueError("Falta la clave 'image' en el JSON.")
        imagen = readDataURL(data_url)

    if imagen is None:
        raise ValueError('La imagen no se pudo decodificar.')

    return imagen


# confidenceThreshold = 0.6
@ocr_bp.route('/anverso', methods=['POST'])
@token_required
def verificarAnverso():

    parsed = _parse_request(request)
    
    efirmaId = parsed['efirma_id']
    notify_progress(efirmaId, 'start', 'Iniciando verificación del anverso...', status='processing', extra={'side': 'anverso'})
    personaData = parsed['persona_data']
    documentoData = parsed['documento_data']
    allFrames = parsed['all_frames']
    ladoDocumento = parsed['lado_documento']
    tipoDocumento = parsed['tipo_documento']
    nombre = parsed['nombre'] or ''
    apellido = parsed['apellido'] or ''
    numeroDocumento = parsed['numero_documento']
    userCountry = parsed['user_country']
    tries = parsed['tries']
    ocr =  parsed['ocr']
    textAngle = parsed['text_angle']

    # Si el cliente no manda OCR (front nuevo o cliente interno), se calcula
    # localmente con PaddleOCR sobre la imagen original antes de rotarla.
    ocr, textAngle, ocrSource = _resolver_ocr(documentoData, ocr, textAngle)

    confidenceThreshold = 0.70 if tries >= 1 else 0.70

    # resolution = 600 if tries <=1 else 1080
    resolution = 1080

    countryData = controlador_db.selectData(f'''
      SELECT mrz,barcode,ocr,yolo_labels FROM pki_validacion.pais as pais 
      WHERE pais.codigo = "{userCountry}"''', ())

    mrzData = json.loads(countryData[0])
    barcodeData = json.loads(countryData[1])
    ocrData = json.loads(countryData[2])
    yoloLabels = countryData[3]
    yoloLabels = yoloLabels.split(',')

    # resultsDict = {}

    resultsDict = {
      "barcode": None,
      "confidence": 0.99,
      "document": {
          "code": "",
          "country": "",
          "countryCheck": "",
          "isExpired": None,
          "type": "",
          "typeCheck": ""
      },
      "face": False,
      "documentFace": None,
      "image": "",
            "mrz": {
                "code": None,
                "data": {
                    "lastName": "",
                    "name": "",
                    "documentNumber": "",
                    "dateOfBirth": "",
                    "expirationDate": "",
                    "nationality": "",
                    "sex": "",
                    "mrzType": ""
                },
                "percentages": {
                    "lastName": 0,
                    "name": 0
                }
            },
            "ocr": {
          "data": {
              "ID": "",
              "lastName": "",
              "name": ""
          },
          "percentage": {
              "ID": 0,
              "lastName": 0,
              "name": 0
          }
      },
      "mismatches": [],
      "hasMismatch": False,
    }
    messages = []
    mismatches = []
    faceDetected = False
    checkSide = {}
    documentoOrientado = rotateImage(documentoData, textAngle)

    notify_progress(efirmaId, 'face_detection', 'Detectando rostro en el documento...', status='processing')
    detectFaceInitTime = time.time()
    documentSelfie = searchDocumentSelfie(
      yoloLabels=yoloLabels,
      img=documentoData,
      useCountry=userCountry,
      documentType=tipoDocumento
    )
    detectFaceEndTime = time.time()
    detectFaceTime = detectFaceEndTime - detectFaceInitTime
    getFacesInit = time.time()
    extractFace = extractFaces(documentoOrientado, anti_spoofing=False)

    getFacesEnd = time.time()
    getFaces = getFacesEnd - getFacesInit

    if (extractFace):
        resultsDict['documentFace'] = extractFace
        for face in extractFace:
            faceDetected = face.get('detected')
            resultsDict['faceDetected'] = faceDetected
            checkSide['faceDetected'] = faceDetected
            if not faceDetected:
                messages.append("No se detectó el rostro en la fotografía del documento.")

    # return jsonify(extractFace)

    selfieOrientada = personaData

    preprocessedDocument = preprocessing(
      documentoOrientado,
      resolution,
      filters='sharp'
    )

    # ─── Comparación facial con múltiples frames ───
    # Si tenemos allFrames del video de liveness, comparar cada uno contra
    # el rostro del documento y seleccionar el que mejor coincida.
    # Si no hay allFrames, usar solo la selfie original (fallback).
    notify_progress(efirmaId, 'face_comparison', 'Comparando rostro con prueba facial...', status='processing')
    faceComparisonInit = time.time()

    if allFrames and len(allFrames) >= 1:
        print(f"[Anverso] Comparando {len(allFrames)} frames del video contra el documento...")
        # recognize devuelve: (is_same, max_similarity, best_frame)
        face, confidence, bestFrame = recognize(allFrames, documentSelfie)

        # Si encontramos un mejor frame, guardar su dataURL en el resultado
        if bestFrame is not None:
            resultsDict['bestFrame'] = frame_to_dataurl(bestFrame)
            print(f"[Anverso] Mejor frame encontrado, confianza: {confidence:.4f}")
        else:
            # Fallback: si recognize no encontró un buen frame, usar selfie original
            print("[Anverso] No se encontró buen frame, usando selfie original como fallback")
            resultsDict['bestFrame'] = None
            face, confidence, _ = recognize([selfieOrientada], documentSelfie)

        resultsDict['framesAnalyzed'] = len(allFrames)
    else:
        # Fallback: sin frames del video, usar solo la selfie
        print("[Anverso] Sin frames del video, usando selfie original")
        face, confidence, _ = recognize([selfieOrientada], documentSelfie)
        resultsDict['bestFrame'] = None
        resultsDict['framesAnalyzed'] = 0

    faceComparisonEnd = time.time()
    print(f"[Anverso] Tiempo comparación facial: {faceComparisonEnd - faceComparisonInit:.3f}s")

    resultsDict['face'] = face
    resultsDict['confidence'] = confidence
    checkSide['face'] = face
    if (confidence >= confidenceThreshold):
        messages.append('El rostro del documento no coincide con el de su prueba facial.')

    
    notify_progress(efirmaId, 'doc_validation', 'Validando tipo de documento y país...', status='processing')
    detectInit = time.time()
    document_section, doc_check, doc_messages, croppedImage = validateDocument(
        documentoOrientado,
        ocr,
        tipoDocumento,
        ladoDocumento,
        userCountry,
        ocrData,
        yoloLabels
    )

    detectEnd = time.time()

    detectTime = detectEnd - detectInit

    if (croppedImage is not None):
        resultsDict['image'] = croppedImage
    else:
        resultsDict['image'] = imageToDataURL(preprocessedDocument)

    # Fusionar resultados de validación de documento
    checkSide.update(doc_check)
    messages.extend(doc_messages)
    resultsDict['document'] = document_section

    numeroDocumento = _formatDocumentNumber(numeroDocumento) or ''

    nombre = textNormalize(nombre)
    apellido = textNormalize(apellido)

    notify_progress(efirmaId, 'name_validation', 'Validando nombre, apellido y número de documento...', status='processing')
    nombreOcr, pctNombre = validacionOCR(
      ocr,
      nombre,
      onlyNumbers=False
    )
    apellidoOcr, pctApellido = validacionOCR(ocr, apellido, onlyNumbers=False)
    numeroOcr, pctNumero = validacionOCR(ocr, numeroDocumento, onlyNumbers=True)

    checkSide['percentName'] = True if pctNombre >= OCR_MATCH_THRESHOLD else False
    checkSide['percentLastname'] = True if pctApellido >= OCR_MATCH_THRESHOLD else False
    checkSide['percentID'] = True if pctNumero >= OCR_MATCH_THRESHOLD else False

    ocrReadable = hasReadableOcr(ocr)

    evaluateField(mismatches, messages, 'name', 'ocr', nombre, pctNombre,
                  readable=ocrReadable)
    evaluateField(mismatches, messages, 'lastName', 'ocr', apellido, pctApellido,
                  readable=ocrReadable)
    evaluateField(mismatches, messages, 'ID', 'ocr', numeroDocumento, pctNumero,
                  readable=ocrReadable)

    resultsDict['ocr'] = {
        'data': {
          'name': nombreOcr,
          'lastName': apellidoOcr,
          'ID': numeroOcr
        },
        'percentage': {
          'name': pctNombre,
          'lastName': pctApellido,
          'ID': pctNumero
        }
    }

    hasbarcode, barcodeType, barcodetbr = barcodeSide(
      documentType=tipoDocumento,
      documentSide=ladoDocumento,
      barcodeData=barcodeData
    )
    barcodeIsOptional = barcodeData[tipoDocumento]["optional"]

    barcodeTime = None

    if hasbarcode:
        notify_progress(efirmaId, 'barcode', 'Leyendo código de barras del documento...', status='processing')
        barcodeInit = time.time()
        detectedBarcodes = barcodeReader(
          preprocessedDocument,
          efirmaId,
          ladoDocumento,
          barcodeType,
          barcodetbr
        )

        barcodeEnd = time.time()
        barcodeTime = barcodeEnd - barcodeInit
        detectedBarcodes = True if (len(detectedBarcodes) >= 1) else False

        if barcodeIsOptional:
            if detectedBarcodes:
                resultsDict['barcode'] = detectedBarcodes
                checkSide['barcode'] = detectedBarcodes
        else:
            resultsDict['barcode'] = detectedBarcodes
            checkSide['barcode'] = detectedBarcodes
            if not detectedBarcodes:
                messages.append(
                  'No se pudo leer el código de barras. Asegúrese de que no tenga reflejos y esté enfocado.'
                )

    mrzLetter, documentMRZ = MRZSide(
        documentType=tipoDocumento,
        documentSide=ladoDocumento,
        mrzData=mrzData
    )

    mrzIsOptional = mrzData[tipoDocumento]['optional']

    mrzTime = None

    if documentMRZ:
        notify_progress(efirmaId, 'mrz', 'Leyendo y validando zona MRZ...', status='processing')
        mrzInit = time.time()
        mrz = extractMRZ(preprocessedDocument)
        mrzEnd = time.time()

        mrzTime = mrzEnd - mrzInit

        if (mrz == "No se pudo detectar MRZ válido en la imagen." and not mrzIsOptional):
            messages.append('No se pudo leer la zona de lectura mecánica (MRZ). Verifique que esté nítida y visible.')

        if isValidMrz(mrz):
            if (userCountry == 'HND' and tipoDocumento =='PASAPORTE' and checkSide['documentValidation'] == False):
                if (mrz['type'] == 'P<'):
                    checkSide['documentValidation'] = True
                    resultsDict['document']['type'] = 'Pasaporte'
                    resultsDict['document']['typeCheck'] = True
                else:
                  messages.append('El documento presentado no coincide con el tipo seleccionado por usted.')

                if (mrz['country'] == 'HND' and checkSide['countryValidation'] == False):
                    checkSide['countryValidation'] = True
                    resultsDict['document']["code"] = 'HND'
                    resultsDict['document']['country'] = 'HONDURAS'
                    resultsDict['document']['countryCheck'] = True
                else:
                  messages.append('El país emisor del documento no coincide con el país seleccionado.')

            extractName = mrzInfo(
              mrz=mrz['raw_text'].replace("\n", "") if 'raw_text' in mrz else '',
              searchTerm=nombre
            )
            extractLastname = mrzInfo(
              mrz=mrz['raw_text'].replace("\n", "") if 'raw_text' in mrz else '',
              searchTerm=apellido
            )

            nameMRZ = comparisonMRZInfo([extractName], nombre, 'name')
            lastNameMRZ = comparisonMRZInfo([extractLastname], apellido, 'surname')

            #Si MRZ no es opcional, siempre se agrega.
            #Si es opcional, solo si se detecta.
            if (not mrzIsOptional) or (mrzIsOptional and 'raw_text' in mrz):
                resultsDict['mrz'] = {
                  'code': mrz['raw_text'] if 'raw_text' in mrz else 'No se pudo detectar MRZ válido en la imagen.',
                  'data': {
                    'name': nameMRZ['data'] if len(nameMRZ['data']) >= 1 else '',
                    'lastName': lastNameMRZ['data'] if len(lastNameMRZ['data']) >= 1 else '',
                  },
                  'percentages': {
                    'name': nameMRZ['percent'],
                    'lastName': lastNameMRZ['percent']
                  },
                  'extractedData': {
                    'name': nameMRZ['data'] if len(nameMRZ['data']) >= 1 else '',
                    'lastName': lastNameMRZ['data'] if len(lastNameMRZ['data']) >= 1 else '',
                    'documentNumber': mrz.get('number', ''),
                    'dateOfBirth': mrz.get('date_of_birth', ''),
                    'expirationDate': mrz.get('expiration_date', ''),
                    'nationality': mrz.get('nationality', ''),
                    'sex': mrz.get('sex', ''),
                    'mrzType': mrz.get('mrz_type', '')
                    }
                }

            # Si MRZ no es opcional, siempre se agregan los checks y mensajes
            if not mrzIsOptional:
                checkSide['nameMrz'] = True if nameMRZ['percent'] >= MRZ_MATCH_THRESHOLD else False
                checkSide['lastNameMrz'] = True if lastNameMRZ['percent'] >= MRZ_MATCH_THRESHOLD else False
                evaluateField(mismatches, messages, 'name', 'mrz', nombre,
                              nameMRZ['percent'],
                              readable=bool(mrz.get('raw_text')),
                              detectedValue=nameMRZ['data'])
                evaluateField(mismatches, messages, 'lastName', 'mrz', apellido,
                              lastNameMRZ['percent'],
                              readable=bool(mrz.get('raw_text')),
                              detectedValue=lastNameMRZ['data'])
            # Si MRZ es opcional, solo se agregan los checks si cumplen el porcentaje, no se agregan mensajes
            elif mrzIsOptional and 'raw_text' in mrz:
                if nameMRZ['percent'] >= MRZ_MATCH_THRESHOLD:
                    checkSide['nameMrz'] = True
                if lastNameMRZ['percent'] >= MRZ_MATCH_THRESHOLD:
                    checkSide['lastNameMrz'] = True
        else:
            # Si MRZ no es opcional, siempre se agrega aunque el score sea bajo
            if not mrzIsOptional:
                resultsDict['mrz'] = {
                  'code': "No se pudo detectar MRZ válido en la imagen.",
                  'data': {
                    'name': '',
                    'lastName': ''
                  },
                  'percentages': {
                    'name': 0,
                    'lastName': 0
                  },
                  "extractedData": {
                    'name': '',
                    'lastName': '',
                    'documentNumber': '',
                    'dateOfBirth': '',
                    'expirationDate': '',
                    'nationality': '',
                    'sex': '',
                    'mrzType': ''
                  }
                }

                messages.append(
                    'No se pudo leer la zona de lectura mecánica (MRZ). Verifique que esté nítida y visible.'
                )
                checkSide['nameMrz'] = False
                checkSide['lastNameMrz'] = False

    valid_side, _, _ = results(49, 'AUTOMATICA', checkSide)

    resultsDict['mismatches'] = mismatches
    resultsDict['hasMismatch'] = len(mismatches) > 0
    resultsDict['messages'] = messages
    resultsDict['ocrSource'] = ocrSource

    final_valid = (confidence <= confidenceThreshold and valid_side and faceDetected and len(messages) <= 0)
    resultsDict['validSide'] = bool(final_valid)
    notify_progress(
        efirmaId,
        'completed',
        'Verificación de anverso finalizada',
        status='success' if final_valid else 'warning',
        extra={'validSide': resultsDict['validSide'], 'messages': messages}
    )
    return jsonify(resultsDict)




#rutas para el front

@ocr_bp.route('/reverso', methods=['POST'])
@token_required
def verificarReverso():
    
    messages = []
    mismatches = []

    is_testing = request.args.get('testing', 'false').lower() == 'true'

    if is_testing:
        efirmaId = request.form.get('id')
        imagenPersona = request.files.get('imagenPersona')
        imagenDocumento = request.files.get('imagen')
        ladoDocumento = request.form.get('ladoDocumento')
        tipoDocumento = request.form.get('tipoDocumento')
        nombre = request.form.get('nombre')
        apellido = request.form.get('apellido')
        numeroDocumento = request.form.get('documento')
        userCountry = request.form.get('country')
        tries = request.form.get('tries')
        tries = int(tries)
        imagenDocumento = fileCv2(imagenDocumento)
        ocr = request.form.get('ocr')
        textAngle = request.form.get('textAngle')
    else:
        reqBody = request.get_json()
        efirmaId = reqBody.get('id')
        imagenPersona = None  # Not used in non-testing
        imagenDocumento = reqBody.get('imagen')
        ladoDocumento = reqBody.get('ladoDocumento')
        tipoDocumento = reqBody.get('tipoDocumento')
        nombre = reqBody.get('nombre')
        apellido = reqBody.get('apellido')
        numeroDocumento = reqBody.get('documento')
        userCountry = reqBody.get('country')
        tries = reqBody.get('tries')
        tries = int(tries)
        imagenDocumento = readDataURL(imagenDocumento)
        ocr = reqBody.get('ocr')
        textAngle = reqBody.get('textAngle')

    notify_progress(efirmaId, 'start', 'Iniciando verificación del reverso...', status='processing', extra={'side': 'reverso'})

    # OCR local si el cliente no lo manda; se hace antes de rotar la imagen.
    ocr, textAngle, ocrSource = _resolver_ocr(imagenDocumento, ocr, textAngle)

    # resolution = 600 if tries <=1 else 1080

    resolution = 1080

    imagenDocumento = rotateImage(imagenDocumento, textAngle)

    preprocessedDocument = preprocessing(imagenDocumento, resolution, filters='sharp')

    nombre = textNormalize(nombre or '')
    apellido = textNormalize(apellido or '')

    countryData = controlador_db.selectData(f'''
      SELECT mrz,barcode,ocr,yolo_labels FROM pki_validacion.pais as pais 
      WHERE pais.codigo = "{userCountry}"''', ())


    mrzData = json.loads(countryData[0])
    barcodeData = json.loads(countryData[1])
    ocrData = json.loads(countryData[2])
    yoloLabels = countryData[3]
    yoloLabels = yoloLabels.split(',')

    documentoData = None

    resultsDict = {
    "barcode": None,
    "document": {
        "code": "",
        "country": "",
        "countryCheck": "",
        "isExpired": None,
        "type": "",
        "typeCheck": ""
    },
    "image": "",
    "mrz": {
        "code": None,
        "data": {
            "lastName": "",
            "name": "",
        },
        "percentages": {
            "lastName": 0,
            "name": 0
        },
        "extractedData": {
            "lastName": "",
            "name": "",
            "documentNumber": "",
            "dateOfBirth": "",
            "expirationDate": "",
            "nationality": "",
            "sex": "",
            "mrzType": ""
        }
      },
      "mismatches": [],
      "hasMismatch": False
    }


    checkSide = {

    }

    ocr = ocr

    notify_progress(efirmaId, 'doc_validation', 'Validando tipo de documento y país (reverso)...', status='processing')
    detectInit = time.time()
    document_section, doc_check, doc_messages, croppedImage = validateDocument(
        imagenDocumento,
        ocr,
        tipoDocumento,
        ladoDocumento,
        userCountry,
        ocrData,
        yoloLabels
    )
    detectEnd = time.time()

    detectTime = detectEnd - detectInit

    if(croppedImage is not None):
      resultsDict['image'] = croppedImage
    else:
      resultsDict['image'] = imageToDataURL(imagenDocumento)
    

    # Fusionar resultados de validación de documento
    checkSide.update(doc_check)
    messages.extend(doc_messages)
    resultsDict['document'] = document_section


    hasbarcode,barcodeType,barcodetbr  = barcodeSide(documentType=tipoDocumento, documentSide=ladoDocumento, barcodeData=barcodeData)
    barcodeIsOptional = barcodeData[tipoDocumento]["optional"]

    if hasbarcode:
      notify_progress(efirmaId, 'barcode', 'Leyendo código de barras del reverso...', status='processing')
      barcodeInit = time.time()
      detectedBarcodes = barcodeReader(preprocessedDocument, efirmaId, ladoDocumento, barcodeType, barcodetbr)
      barcodeEnd = time.time()
      barcodeTime = barcodeEnd - barcodeInit
      
      detectedBarcodes = True if (len(detectedBarcodes) >= 1) else False

      if barcodeIsOptional:
        if detectedBarcodes:
          resultsDict['barcode'] = detectedBarcodes
          checkSide['barcode'] = detectedBarcodes
      else:
        resultsDict['barcode'] = detectedBarcodes
        checkSide['barcode'] = detectedBarcodes
        if not detectedBarcodes:
          messages.append('No se pudo leer el código de barras. Asegúrese de que no tenga reflejos y esté enfocado.')


    mrzLetter, documentMRZ = MRZSide(documentType=tipoDocumento, documentSide=ladoDocumento, mrzData=mrzData)

    mrzIsOptional = mrzData[tipoDocumento]['optional']

    if documentMRZ:
      notify_progress(efirmaId, 'mrz', 'Leyendo y validando zona MRZ (reverso)...', status='processing')
      mrzInit = time.time()
      mrz = extractMRZ(preprocessedDocument)
      mrzEnd = time.time()

      mrzTime = mrzEnd - mrzInit


      if (mrz == "No se pudo detectar MRZ válido en la imagen." and not mrzIsOptional):
        messages.append('No se pudo leer la zona de lectura mecánica (MRZ). Verifique que esté nítida y visible.')

      if isValidMrz(mrz):
          extractName = mrzInfo(mrz=mrz['raw_text'].replace("\n", "") if 'raw_text' in mrz else '', searchTerm=nombre)
          extractLastname = mrzInfo(mrz=mrz['raw_text'].replace("\n", "") if 'raw_text' in mrz else '', searchTerm=apellido)

          nameMRZ = comparisonMRZInfo([extractName], nombre, 'name')
          lastNameMRZ = comparisonMRZInfo([extractLastname], apellido, 'surname')

          # Si MRZ no es opcional, siempre se agrega. Si es opcional, solo si se detecta.
          if (not mrzIsOptional) or (mrzIsOptional and 'raw_text' in mrz):
            resultsDict['mrz'] = {
              'code': mrz['raw_text'] if 'raw_text' in mrz else 'No se pudo detectar MRZ válido en la imagen.',
              'data': {
                'name': nameMRZ['data'] if len(nameMRZ['data']) >= 1 else '',
                'lastName': lastNameMRZ['data'] if len(lastNameMRZ['data']) >= 1 else ''
              },
              'percentages': {
                'name': nameMRZ['percent'],
                'lastName': lastNameMRZ['percent']
              },
              "extractedData": {
                'name': nameMRZ['data'] if len(nameMRZ['data']) >= 1 else '',
                'lastName': lastNameMRZ['data'] if len(lastNameMRZ['data']) >= 1 else '',
                'documentNumber': mrz.get('number', ''),
                'dateOfBirth': mrz.get('date_of_birth', ''),
                'expirationDate': mrz.get('expiration_date', ''),
                'nationality': mrz.get('nationality', ''),
                'sex': mrz.get('sex', ''),
                'mrzType': mrz.get('mrz_type', '')
              }
            }

          # El aviso de nombre/apellido se aplica siempre que el MRZ sea válido,
          # sea opcional o no, para que el frontend muestre qué dato no coincide.
          evaluateField(mismatches, messages, 'name', 'mrz', nombre,
                        nameMRZ['percent'],
                        readable=bool(mrz.get('raw_text')),
                        detectedValue=nameMRZ['data'])
          evaluateField(mismatches, messages, 'lastName', 'mrz', apellido,
                        lastNameMRZ['percent'],
                        readable=bool(mrz.get('raw_text')),
                        detectedValue=lastNameMRZ['data'])

          # Si MRZ no es opcional, siempre se agregan los checks
          if not mrzIsOptional:
            checkSide['nameMrz'] = True if nameMRZ['percent'] >= MRZ_MATCH_THRESHOLD else False
            checkSide['lastNameMrz'] = True if lastNameMRZ['percent'] >= MRZ_MATCH_THRESHOLD else False
          # Si MRZ es opcional, solo se agregan los checks si cumplen el porcentaje
          elif mrzIsOptional and 'raw_text' in mrz:
            if nameMRZ['percent'] >= MRZ_MATCH_THRESHOLD:
              checkSide['nameMrz'] = True
            if lastNameMRZ['percent'] >= MRZ_MATCH_THRESHOLD:
              checkSide['lastNameMrz'] = True
      else:
        # Si MRZ no es opcional, siempre se agrega aunque el score sea bajo
        if not mrzIsOptional:
            resultsDict['mrz'] = {
              'code': "No se pudo detectar MRZ válido en la imagen.",
              'data': {
                'name': '',
                'lastName': ''
              },
              'percentages': {
                'name': 0,
                'lastName': 0
              },
              "extractedData": {
                  'name': '',
                  'lastName': '',
                  'documentNumber': '',
                  'dateOfBirth': '',
                  'expirationDate': '',
                  'nationality': '',
                  'sex': '',
                  'mrzType': ''
                }
            }

            messages.append('No se pudo leer la zona de lectura mecánica (MRZ). Verifique que esté nítida y visible.')
            checkSide['nameMrz'] = False
            checkSide['lastNameMrz'] = False


    validSide, _, _percent = results(51, 'AUTOMATICA', checkSide)

    # logsPath = checkLogsFile()
    # logString = f"reverso; data-server: {getTime};  deteccion-documento: {detectTime}; mrz: {mrzTime}; codigo-barra: {barcodeTime};\n"
    # addLog(logsPath, logString)


    resultsDict['mismatches'] = mismatches
    resultsDict['hasMismatch'] = len(mismatches) > 0
    resultsDict['messages'] = messages
    resultsDict['ocrSource'] = ocrSource

    resultsDict['validSide'] = validSide
    notify_progress(
        efirmaId,
        'completed',
        'Verificación de reverso finalizada',
        status='success' if (validSide and len(messages) <= 0) else 'warning',
        extra={'validSide': validSide, 'messages': messages}
    )

    return jsonify(resultsDict)



# ─── Extraccion OCR local (equivalente a validacion-ocr-back) ────────────────

@ocr_bp.route('/text', methods=['POST'])
@token_required
def ocrTexto():
    """OCR de la imagen completa.

    Contrato equivalente a ``POST {ocr_url}/ocr`` del microservicio.
    """
    testing = request.args.get('testing', 'false').lower() == 'true'

    try:
        imagen = _decode_imagen_ocr(request, testing)
        return jsonify(ocr_engine.extract_text(imagen))
    except Exception as e:
        print(f'[ocr] /text fallo: {e}')
        return jsonify({'error': str(e)}), 500


@ocr_bp.route('/rotate', methods=['POST'])
@token_required
def ocrRotate():
    """Angulo de orientacion del documento (y texto detectado)."""
    testing = request.args.get('testing', 'false').lower() == 'true'

    try:
        imagen = _decode_imagen_ocr(request, testing)
        return jsonify(ocr_engine.extract_rotate(imagen))
    except Exception as e:
        print(f'[ocr] /rotate fallo: {e}')
        return jsonify({'error': str(e)}), 500


@ocr_bp.route('/yolo-ocr', methods=['POST'])
@token_required
def ocrYolo():
    """OCR por regiones YOLO.

    Contrato equivalente a ``POST {ocr_url}/yolo-ocr``. Acepta tanto
    ``[{"label", "crop"}]`` como el JSON de ``/document/detection?all=true``.
    """
    body = request.get_json(silent=True) or {}

    try:
        data_url = body.get('image')
        if not data_url:
            raise ValueError("Falta la clave 'image' en el JSON.")

        labels = body.get('labels')
        if labels is None:
            raise ValueError("Falta la clave 'labels' en el JSON.")

        imagen = readDataURL(data_url)
        if imagen is None:
            raise ValueError('La imagen no se pudo decodificar.')

        return jsonify(ocr_engine.extract_by_labels(
            imagen,
            labels,
            body.get('noOcrLabels', ''),
        ))
    except Exception as e:
        print(f'[ocr] /yolo-ocr fallo: {e}')
        return jsonify({'error': str(e)}), 500


@ocr_bp.route('/status', methods=['GET'])
@token_required
def ocrStatus():
    """Estado del motor OCR local (sin forzar la carga del modelo)."""
    return jsonify(ocr_engine.status()), 200


# nose usa
@ocr_bp.route('/document', methods=['POST'])
@token_required
def documentValidation():
  # video = request.files.get('video')

  path = request.args.get("path")
  interval = request.args.get("intervalo")
  interval = int(interval) if interval is not None else 1000
  documentType = request.args.get("documentType")
  documentSide = request.args.get("documentSide")

  document = f'{documentType}_{documentSide}'

  countryData = controlador_db.selectData(f'''
      SELECT mrz,barcode,ocr,yolo_labels FROM pki_validacion.pais as pais 
      WHERE pais.codigo = "COL"''', ())


  mrzData = json.loads(countryData[0])
  barcodeData = json.loads(countryData[1])
  ocrData = json.loads(countryData[2])
  yoloLabels = countryData[3]
  yoloLabels = yoloLabels.split(',')

  frames = getFrames(video_path=path, interval_ms=interval)

  initTime = time.time()

  classes = []

  frameCounter = 0

  for frame in frames:
      frameCounter += 1
      data, detected_classes = yoloTesting(
          frame,
          "./models/colombia-v0.1.pt",
          yoloLabels
      )

      isDocument = False

      if document in detected_classes:
          isDocument = True

      classes.append({"frame": frameCounter, "classes": data, "documentDetected": isDocument})


  endTime = time.time()
  total = endTime - initTime
  print(total)

  return jsonify({
    'totalTime': total,
    'framesResults': classes
  })