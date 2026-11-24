FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
COPY vendor/nonnymizer vendor/nonnymizer
RUN pip install --no-cache-dir -r requirements.txt ./vendor/nonnymizer
COPY server.py .
EXPOSE 8000 8080
CMD ["python", "server.py"]
