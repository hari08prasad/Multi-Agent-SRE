FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

COPY services/checkout/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY services/common ./services/common
COPY services/checkout ./services/checkout

EXPOSE 8003
CMD ["uvicorn", "services.checkout.main:app", "--host", "0.0.0.0", "--port", "8003", "--no-access-log"]
