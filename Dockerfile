FROM python:3.11-slim
WORKDIR /app/backend
COPY backend/requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY shared /app/shared
COPY backend ./
# One process only: analyses run on in-process threads.
CMD exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}
