FROM python:3.12-slim

RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml ./
COPY src ./src
COPY static ./static
COPY templates ./templates

RUN pip install --no-cache-dir -e .

EXPOSE 8090

CMD ["python", "-m", "uvicorn", "subtitle_translator.web.app:app", "--host", "0.0.0.0", "--port", "8090"]
