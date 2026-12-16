FROM python:3.13-slim AS base
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 OMP_THREAD_LIMIT=1
RUN apt-get update \
 && apt-get install -y --no-install-recommends tesseract-ocr tesseract-ocr-por \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock

FROM base AS testes
COPY pyproject.toml README.md ./
COPY src src
COPY tests tests
RUN pip install --no-cache-dir -e ".[dev]"
CMD ["pytest", "-q", "-p", "no:cacheprovider"]

FROM base AS producao
COPY pyproject.toml README.md ./
COPY src src
RUN pip install --no-cache-dir --no-deps . && rm -rf src
USER 1000:1000
CMD ["uvicorn", "boleto_servico.api:criar_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
