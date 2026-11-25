FROM python:3.14-slim
# NER_MODEL: spaCy model for person names; empty disables NER. NER_TORCH: torch build for en_core_web_trf (e.g. cpu).
ARG NER_MODEL=en_core_web_md
ARG NER_MODEL_VERSION=3.8.0
ARG NER_TORCH=
WORKDIR /app
COPY requirements.txt .
COPY vendor/nonnymizer vendor/nonnymizer
RUN if [ -n "$NER_TORCH" ]; then pip install --no-cache-dir torch --index-url "https://download.pytorch.org/whl/$NER_TORCH"; fi \
 && pip install --no-cache-dir -r requirements.txt './vendor/nonnymizer[ner]' \
 && if [ -n "$NER_MODEL" ]; then pip install --no-cache-dir \
      "https://github.com/explosion/spacy-models/releases/download/$NER_MODEL-$NER_MODEL_VERSION/$NER_MODEL-$NER_MODEL_VERSION-py3-none-any.whl"; fi
ENV NER_MODEL=${NER_MODEL}
COPY catalogs /catalogs
COPY server.py setup.sh ./
EXPOSE 8000 8080
CMD ["python", "server.py"]
