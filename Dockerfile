FROM python:3.12-slim
ARG NER_MODEL=en_core_web_md
ARG NER_MODEL_VERSION=3.8.0
WORKDIR /app
COPY requirements.txt .
COPY vendor/nonnymizer vendor/nonnymizer
RUN pip install --no-cache-dir -r requirements.txt './vendor/nonnymizer[ner]' \
    https://github.com/explosion/spacy-models/releases/download/${NER_MODEL}-${NER_MODEL_VERSION}/${NER_MODEL}-${NER_MODEL_VERSION}-py3-none-any.whl
ENV NER_MODEL=${NER_MODEL}
COPY server.py .
EXPOSE 8000 8080
CMD ["python", "server.py"]
