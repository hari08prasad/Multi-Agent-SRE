FROM python:3.12-slim

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

COPY services/inventory/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

COPY services/common ./services/common
COPY services/inventory ./services/inventory

EXPOSE 8001
CMD ["uvicorn", "services.inventory.main:app", "--host", "0.0.0.0", "--port", "8001", "--no-access-log"]
