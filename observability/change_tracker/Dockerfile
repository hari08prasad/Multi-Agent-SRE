FROM python:3.12-slim

WORKDIR /app

COPY observability/change_tracker/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY observability/change_tracker/tracker.py /app/tracker.py

EXPOSE 9108

CMD ["uvicorn", "tracker:app", "--host", "0.0.0.0", "--port", "9108", "--no-access-log"]
