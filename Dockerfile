FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV YOLO_CONFIG_DIR=/tmp/Ultralytics

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libpq-dev \
    ffmpeg \
    libgl1 \
    libglib2.0-0 \
    libgomp1 \
    libxcb1 \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Versiones fijadas con constraints.txt, alineado con el pip freeze de produccion (O3).
# Mismos pasos que .github/workflows/pytest.yml.
COPY requirements.txt constraints.txt ./

# PyTorch CPU primero (evita ~4 GB de librerias CUDA). PyPI va como indice extra porque el
# indice CPU no replica todas las dependencias de torch; la rueda +cpu sigue teniendo prioridad.
RUN pip install --no-cache-dir -c constraints.txt torch torchvision \
        --index-url https://download.pytorch.org/whl/cpu --extra-index-url https://pypi.org/simple

# Dependencias y, al final, opencv-python-headless en lugar de opencv-python (lo arrastra ultralytics).
RUN pip install --no-cache-dir -r requirements.txt -c constraints.txt && \
    pip uninstall -y opencv-python opencv-python-headless && \
    pip install --no-cache-dir --no-deps -c constraints.txt opencv-python-headless

COPY . .

EXPOSE 8000

# Inicializa/verifica el esquema de base de datos de forma idempotente antes de levantar la API
CMD ["sh", "-c", "python scripts/init_db.py && uvicorn main:app --host 0.0.0.0 --port 8000"]
