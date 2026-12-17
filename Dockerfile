# ─────────────────────────────────────────────────────────────────────────────
# Build en dos etapas:
#   builder  -> compila/descarga wheels (build-essential, cmake, headers)
#   runtime  -> solo librerias compartidas + wheels + codigo + modelos OCR
#
# El OCR ahora corre en este mismo aplicativo (PaddleOCR), por lo que la imagen
# necesita libgomp1 (OpenMP de Paddle) ademas de libgl1 (OpenCV no headless).
# ─────────────────────────────────────────────────────────────────────────────
FROM python:3.11-slim-bookworm AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    python3-dev \
    cmake \
    pkg-config \
    libssl-dev \
    libmariadb-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build

COPY requirements.txt requirements-ocr.txt ./

# `paddlex[ocr,multimodal]` ya trae las dependencias del pipeline OCR.
# `paddleocr` se instala aparte sin dependencias: su metadata pide
# `paddlex[ie,...]`, y el extra `ie` arrastra langchain/openai que no usamos.
#
# Por defecto se instala torch/torchvision CPU: la imagen no tiene CUDA y los
# wheels de PyPI arrastran nvidia-* + triton (varios GB). Para una imagen con
# GPU: docker build --build-arg TORCH_CPU=0 ...
ARG TORCH_CPU=1

RUN mkdir -p /wheels

RUN if [ "$TORCH_CPU" = "1" ]; then \
        printf 'torch==2.7.1+cpu\ntorchvision==0.22.1+cpu\n' > /tmp/torch-cpu.txt && \
        pip wheel --no-cache-dir --wheel-dir /wheels --find-links /wheels \
            --extra-index-url https://download.pytorch.org/whl/cpu \
            -c /tmp/torch-cpu.txt --no-deps torch==2.7.1 torchvision==0.22.1; \
    fi

RUN pip install --no-cache-dir --upgrade pip && \
    if [ "$TORCH_CPU" = "1" ]; then \
        pip wheel --no-cache-dir --wheel-dir /wheels --find-links /wheels \
            --extra-index-url https://download.pytorch.org/whl/cpu \
            -c /tmp/torch-cpu.txt -r requirements.txt; \
    else \
        pip wheel --no-cache-dir --wheel-dir /wheels -r requirements.txt; \
    fi && \
    pip wheel --no-cache-dir --wheel-dir /wheels --no-deps -r requirements-ocr.txt

FROM python:3.11-slim-bookworm AS runtime

# libgomp1  -> runtime de PaddlePaddle
# libgl1    -> OpenCV (opencv-contrib-python, no headless)
# libmariadb3 -> connector MariaDB
# tesseract-ocr / ffmpeg -> MRZ y video (comportamiento previo)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgomp1 \
    libgl1 \
    libmariadb3 \
    tesseract-ocr \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /usr/src/app

# /ssl     -> punto de montaje de los PEM de mTLS (bind mount :ro desde el host,
#            NUNCA se copian al build context; ver .dockerignore y README.md).
# /Logs/ekyc -> destino de los accesslog/errorlog de gunicorn. Si no existe,
#            gunicorn no puede abrir sus logs y se pierde todo diagnostico,
#            lo que se manifestaba como "HTTP 502 sin log legible".
RUN mkdir -p /ssl /Logs/ekyc

COPY --from=builder /wheels /wheels

RUN pip install --no-cache-dir --upgrade pip && \
    pip install --no-cache-dir /wheels/*.whl && \
    pip install --no-cache-dir --force-reinstall --no-deps \
        /wheels/opencv_contrib_python-4.10.0.84*.whl && \
    rm -rf /wheels /root/.cache/pip

COPY . .

# La cache se lee al importar paddlex: debe existir como ENV antes del RUN.
# Limitar hilos nativos y desactivar MKL-DNN para evitar SIGSEGV (code 139)
# bajo Gunicorn/Linux cuando conviven Paddle, PyTorch y OpenCV.
ENV PADDLE_PDX_CACHE_HOME=/opt/paddlex-cache \
    PYTHONUNBUFFERED=1 \
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    OPENBLAS_NUM_THREADS=1 \
    FLAGS_use_mkldnn=0 \
    OCR_ENABLE_MKLDNN=0

# Hornea los modelos en la imagen: runtime puede quedar sin red.
# Si se necesita forzar BOS en vez de HuggingFace:
#   docker build --build-arg PADDLE_PDX_MODEL_SOURCE=bos ...
ARG PADDLE_PDX_MODEL_SOURCE=huggingface
ENV PADDLE_PDX_MODEL_SOURCE=${PADDLE_PDX_MODEL_SOURCE}

RUN python tools/preload_ocr_models.py && \
    chmod -R a+rX /opt/paddlex-cache

# A partir de aca no debe haber descargas de modelos en runtime.
ENV HF_HUB_OFFLINE=1

CMD ["gunicorn", "-c", "gunicorn_config.py", "main:app"]
