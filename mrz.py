import datetime
import re
import numpy as np
from passporteye import read_mrz
from passporteye.mrz.text import MRZ
from utilities.check_result import testingCountry
from ocr import validateDocumentCountry
import pytesseract as tess
from utilities.utilidades import extraerPorcentaje
import io
from PIL import ImageFilter, Image
import cv2
import os

if os.name == 'nt':
    tess.pytesseract.tesseract_cmd = r'D:\tesseract\tesseract.exe'

documentMRZ = {
  "COL": {
            "Cédula de ciudadanía": {
                "anverso": False,
                "reverso": False,
                "mrzLetter":"I<"
            },
            "Cédula de extranjería": {
                "anverso": False,
                "reverso": True,
                "mrzLetter":"I<"
            },
            "Permiso por protección temporal": {
                "anverso": False,
                "reverso": False
            },
            "Pasaporte":{
                "anverso":True,
                "reverso":False,
                "mrzLetter":"P<"
            },
            "Cédula digital": {
                "anverso":False,
                "reverso":True,
                "mrzLetter": "IC"
            }
        },
        "PTY":{
            "Cédula de ciudadanía": {
                "anverso": False,
                "reverso": False
            },
            "Cédula de extranjería": {
                "anverso": False,
                "reverso": False
            }
        },
  'HND': {
    "DNI":{
      "anverso": False,
      "reverso": True,
      "mrzLetter":"I<"
    },
    "Carnet de residente": {
      "anverso": False,
      "reverso": True,
      "mrzLetter": "I<"
    },
    "Pasaporte": {
      "anverso": True,
      "reverso": False,
      "mrzLetter": "P<"
    }
  },
  'SLV': {
    "DNI":{
      "anverso": False,
      "reverso": True,
      "mrzLetter":"IDSLV"
    }
  }
}

def MRZSide(documentType, documentSide, mrzData):
  mrz = mrzData[documentType][documentSide]

  mrzLetter = mrzData[documentType]["mrzLetter"]

  return mrzLetter, mrz

def hasMRZ(documentType, mrzData):
  mrzDocumentType = mrzData[documentType]

  mrzCorrespondingSide = []

  for key,value in mrzDocumentType.items():
    if(key != 'mrzLetter'):
      mrzCorrespondingSide.append(value)

  totalMRZ = any(mrzCorrespondingSide)

  return totalMRZ

def validateMRZ(documentType, mrzKeys,mrzData):
  mrzDocumentType = mrzKeys[documentType]

  if(mrzData == None):
    return False

  mrzDataLength =True if (len(mrzData) >= 1) else False

  mrzVerify = False

  if(mrzData.find(mrzDocumentType['mrzLetter']) != -1 ):
    mrzVerify = True
  elif(mrzData.find('<') != -1 ):
    mrzVerify = True

  mrzParameters = [mrzDataLength, mrzVerify]

  mrzValidationResult = all(mrzParameters)

  return mrzValidationResult

#REVISION
# def validateMRZ(documentType, mrzKeys,mrzData):
#   mrzDocumentType = mrzKeys[documentType]

#   mrzDataLength =True if (len(mrzData) >= 1) else False

#   mrzVerify = False

#   if(mrzData.find(mrzDocumentType['mrzLetter']) != -1 ):
#     mrzVerify = True
#   elif(mrzData.find('<') != -1 ):
#     mrzVerify = True

#   mrzParameters = [mrzDataLength, mrzVerify]

#   mrzValidationResult = all(mrzParameters)

#   return mrzValidationResult


def aplicar_filtro_sharp(imagen_pil):
  return imagen_pil.filter(ImageFilter.SHARPEN)

def extractMRZ(img):

  # Convierte la imagen de formato Mat (OpenCV) a PIL
  if isinstance(img, (np.ndarray,)):
    img_pil = Image.fromarray(cv2.cvtColor(img, cv2.COLOR_BGR2RGB))
  else:
    img_pil = img

  # Aplica el filtro sharpen
  img_pil = aplicar_filtro_sharp(img_pil)

  best_result = None
  best_score = -1

  for i in range(4):
    # Convierte de nuevo a bytes para passporteye
    img_bytes = io.BytesIO()
    img_pil.save(img_bytes, format='JPEG')
    img_bytes.seek(0)

    mrz = read_mrz(img_bytes)
    if mrz is not None:
      score = mrz.valid_score
      if score is None:
        score = 0
      if score > best_score:
        best_score = score
        best_result = mrz.to_dict()
      if score >= 80:
        break

    # Rota la imagen para el siguiente intento
    img_pil = img_pil.rotate(-90, expand=True)

  if best_result:
    return best_result
  else:
    return "No se pudo detectar MRZ válido en la imagen."


  # stringOCR = listToText(ocr)
  # stringOCR = stringOCR.replace(' ','')
  # stringOCR = stringOCR.upper()

  # ocrLength = len(stringOCR)

  # findMrzIndex = stringOCR.find(mrzStartingLetter)

  # if(findMrzIndex == -1):
  #   findMrzIndex = stringOCR.find("<")

  #   if(findMrzIndex == -1):
  #     return 'Requiere verificar – DATOS INCOMPLETOS'

  # mrz = stringOCR[findMrzIndex:ocrLength]

  # mrz = mrzClean(mrz)

  # return mrz

#REVISION
# def extractMRZ(mrzImage):

#   tess.pytesseract.tesseract_cmd = r'C:/Program Files/Tesseract-OCR/tesseract.exe'

#   mrzRGB = cv2.cvtColor(mrzImage, cv2.COLOR_BGR2RGB)
#   pilImage = PIL.Image.fromarray(mrzRGB)

#   imageBytes = io.BytesIO()
#   pilImage.save(imageBytes, format='JPEG')
#   imageBytes.seek(0)

#   mrz = read_mrz(imageBytes)

#   if(mrz is None):
#     return {'name': '', 'surname': ''}, False

#   mrzData = mrz.to_dict()

#   data = {
#     'name': mrzData['names'],
#     'surname': mrzData['surname'],
#     'code':  mrzData['raw_text']
#   }

#   return data, True



def mrzClean(mrz: str) -> str:
  translationTable = str.maketrans('KX', '<<')
  cleanedMrz = mrz.translate(translationTable)
  return cleanedMrz

def _extract_mrz_name_line(raw_text: str, mrz_type: str = '') -> str:
    """Extrae únicamente la línea de nombres/apellidos del MRZ según su tipo (TD1/TD2/TD3)."""
    if not raw_text:
        return ''
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if not lines:
        return ''
    mrz_type_upper = (mrz_type or '').upper()
    if mrz_type_upper == 'TD1' and len(lines) >= 3:
        return lines[2]
    if mrz_type_upper in ('TD2', 'TD3') and len(lines) >= 2:
        return lines[1]
    return lines[-1]


def extractMRZFromText(ocr_text: str):
    """Parsea texto plano extraído por PaddleOCR usando PassportEye (MRZ.from_ocr) sin pytesseract."""
    if not ocr_text or not isinstance(ocr_text, str):
        return None
    lines = [
        re.sub(r'\s+', '', line).upper()
        for line in ocr_text.splitlines()
        if line.strip()
    ]
    # Filtrar líneas candidatas a MRZ (contienen '<' o tienen longitud >= 28)
    mrz_lines = [line for line in lines if '<' in line or len(line) >= 28]
    if len(mrz_lines) < 2:
        return None
    cleaned_text = '\n'.join(mrz_lines[-3:])
    mrz = MRZ.from_ocr(cleaned_text)
    if mrz is not None and (mrz.valid_score or 0) > 0:
        return mrz.to_dict()
    return None


def mrzInfo(mrz, searchTerm):
    # Split the searchTerm into words
    search_terms = [term.strip().upper() for term in searchTerm.split() if term.strip()]

    # Clean MRZ: remove digits and extra '<', split by '<'
    mrz_parts = [re.sub(r'\d', '', part).strip('<').upper() for part in mrz.split('<') if part.strip('<')]

    found = []

    for search in search_terms:
      best_match = ""
      best_percent = 0
      for i, part in enumerate(mrz_parts):
        percent = extraerPorcentaje(search, part)
        if percent > best_percent:
          best_percent = percent
          best_match = part
        # Si el token es mucho más largo que search (faltan separadores '<'), buscar mejor subcadena
        if len(part) > len(search) + 2 and best_percent < 85:
          min_w = max(1, len(search) - 1)
          max_w = min(len(part), len(search) + 1)
          for w in range(min_w, max_w + 1):
            for start in range(len(part) - w + 1):
              sub = part[start:start + w]
              sub_percent = extraerPorcentaje(search, sub)
              if sub_percent > best_percent:
                best_percent = sub_percent
                best_match = sub
      # Try joining with next part if not a good match
      if best_percent < 80:  # threshold, adjust as needed
        for i in range(len(mrz_parts) - 1):
          combined = mrz_parts[i] + mrz_parts[i + 1]
          percent = extraerPorcentaje(search, combined)
          if percent > best_percent:
            best_percent = percent
            best_match = combined
      if best_match:
        found.append(best_match)

    # Remove duplicates and empty strings
    found = list(dict.fromkeys([f for f in found if f]))

    return ' '.join(found)

#REVISION
# def _extract_mrz_name_line(raw_text: str, mrz_type: str = '') -> str:
    """Extrae únicamente la línea de nombres/apellidos del MRZ según su tipo (TD1/TD2/TD3)."""
    if not raw_text:
        return ''
    lines = [line.strip() for line in raw_text.splitlines() if line.strip()]
    if not lines:
        return ''
    mrz_type_upper = (mrz_type or '').upper()
    if mrz_type_upper == 'TD1' and len(lines) >= 3:
        return lines[2]
    if mrz_type_upper in ('TD2', 'TD3') and len(lines) >= 2:
        return lines[1]
    return lines[-1]


def extractMRZFromText(ocr_text: str):
    """Parsea texto plano extraído por PaddleOCR usando PassportEye (MRZ.from_ocr) sin pytesseract."""
    if not ocr_text or not isinstance(ocr_text, str):
        return None
    lines = [
        re.sub(r'\s+', '', line).upper()
        for line in ocr_text.splitlines()
        if line.strip()
    ]
    # Filtrar líneas candidatas a MRZ (contienen '<' o tienen longitud >= 28)
    mrz_lines = [line for line in lines if '<' in line or len(line) >= 28]
    if len(mrz_lines) < 2:
        return None
    cleaned_text = '\n'.join(mrz_lines[-3:])
    mrz = MRZ.from_ocr(cleaned_text)
    if mrz is not None and (mrz.valid_score or 0) > 0:
        return mrz.to_dict()
    return None


# def mrzInfo(mrz, searchTerm):

#   found = []
  
#   if mrz in searchTerm or searchTerm in mrz:
#     stripData = mrz.strip()
#     found.append(stripData)

#   joinedFounds = ' '.join(found)

#   return joinedFounds

def comparisonMRZInfo(termList:list, comparisonTerm:str, type:str):
  
  if(type == 'name'):
    comparisonLen = len(comparisonTerm.split(" "))
    comparisonTerm = comparisonTerm.split(" ")[0] if comparisonLen >= 2 else comparisonTerm


  if not termList or not comparisonTerm:
    return  {'percent': 0, 'data': ''}

  percentages = []
  for term in termList:
    if(type == 'name'):
      termLen = len(term.split(" "))
      term = term.split(" ")[0] if termLen >= 2 else term
    percent = extraerPorcentaje(comparisonTerm, term)
    percentages.append({'percent': percent, 'data': term})

  maxPercentage = max(percentages, key=lambda x: x['percent'], default={'percent': 0, 'data': ''})

  return maxPercentage

def extractDate(data):
    datePattern = r'\d+[MF]\d+'

    datesFound = []
    
    for line in data:
        match = re.search(datePattern, line)
        if(match is not None):
            datesFound.append(match.string)

    dates = ' '.join(datesFound)

    return dates

def expiracyDateMRZ(ocrData):

    currentDate = datetime.date.today()

    extraction = extractDate(data=ocrData)

    expiracyDateFound = ''

    searchChars = ['M', 'F']

    for char in searchChars:
      find = extraction.find(char)
      if(find != -1):
        substringStart = find + 1
        substringEnd = substringStart + 6
        dateFound = extraction[substringStart:substringEnd]
        year = int('20'+dateFound[0:2])
        month = int(dateFound[2:4])
        day = int(dateFound[4:6])
        date = datetime.date(year, month, day)
        expiracyDateFound = date
    
    if(expiracyDateFound <= currentDate):
      return True

    return False


def validateMrz(document, documentType, documentSide, nombre, apellido, userCountry,mrzData):
    """Procesa MRZ si aplica; retorna mrz_section, check_side_updates, messages, and possible document country updates.
    """
    messages = []
    check_side = {}
    mrz_section = None

    mrz_letter, document_mrz = MRZSide(documentType=documentType, documentSide=documentSide, mrzData=mrzData)
    if document_mrz:
        mrz = extractMRZ(document)
        if mrz == "No se pudo detectar MRZ válido en la imagen.":
            messages.append('No se pudo detecar el código mrz del documento.')
            mrz_raw = ''
            mrz_name_line = ''
        else:
            mrz_raw = mrz.get('raw_text', '').replace('\n', '')
            mrz_name_line = _extract_mrz_name_line(mrz.get('raw_text', ''), mrz.get('mrz_type', ''))

        extract_name = mrzInfo(mrz=mrz_name_line, searchTerm=nombre)
        extract_lastname = mrzInfo(mrz=mrz_name_line, searchTerm=apellido)

        name_mrz = comparisonMRZInfo([extract_name], nombre, 'name')
        lastname_mrz = comparisonMRZInfo([extract_lastname], apellido, 'surname')

        mrz_section = {
            'code': mrz_raw if mrz_raw else 'No se pudo detectar MRZ válido en la imagen.',
            'data': {
                'name': name_mrz['data'] if len(name_mrz['data']) >= 1 else '',
                'lastName': lastname_mrz['data'] if len(lastname_mrz['data']) >= 1 else '',
                'documentNumber': mrz.get('number', ''),
                'dateOfBirth': mrz.get('date_of_birth', ''),
                'expirationDate': mrz.get('expiration_date', ''),
                'nationality': mrz.get('nationality', ''),
                'sex': mrz.get('sex', ''),
                'mrzType': mrz.get('mrz_type', '')
            },
            'percentages': {
                'name': name_mrz['percent'],
                'lastName': lastname_mrz['percent']
            }
        }

        check_side['mrzNamePercent'] = 'OK' if name_mrz['percent'] >= 50 else '!OK'
        check_side['mrzLastNamePercent'] = 'OK' if lastname_mrz['percent'] >= 50 else '!OK'

        if name_mrz['percent'] <= 50:
            messages.append('No se encontró el nombre en el codigo mrz.')
        if lastname_mrz['percent'] <= 50:
            messages.append('No se encontró el apellido en el codigo mrz.')

        # Si en MRZ viene country -> validar
        if 'country' in (mrz or {}):
            country_code_pre, country_detected_pre, doc_country_validation_pre = validateDocumentCountry([mrz.get('country')], country=userCountry)
            code_c, country_name, country_validation = testingCountry([
                {'country': country_code_pre, 'countryDetected': country_detected_pre, 'validation': doc_country_validation_pre}
            ])

            if country_validation != 'OK':
                messages.append('El país del documento no coincide.')

            document_country_update = {
                'code': code_c,
                'country': country_name,
                'countryCheck': country_validation
            }

            check_side['countryValidation'] = country_validation
            return mrz_section, check_side, messages, document_country_update

        # si MRZ no trae country, se deja que el flujo superior valide por OCR
        return mrz_section, check_side, messages, None

    # no MRZ
    return {
        'code': '',
        'data': {'name': '', 'lastName': '', 'documentNumber': '', 'dateOfBirth': '', 'expirationDate': '', 'nationality': '', 'sex': '', 'mrzType': ''},
        'percentages': {'name': 0, 'lastName': 0}
    }, {}, [], None