FROM python:3.12-slim

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY lockapp ./lockapp

ENV LOCK_DB_PATH=/data/lock.db
EXPOSE 8000

CMD ["uvicorn", "lockapp.main:app", "--host", "0.0.0.0", "--port", "8000"]
