ARG BUILD_FROM
FROM python:3.12-slim-bookworm

COPY requirements.txt /requirements.txt
RUN pip install --no-cache-dir -r /requirements.txt

COPY app /app
WORKDIR /app
CMD ["python3", "-u", "/app/main.py"]
