FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY trace_validator.py .

RUN chmod +x trace_validator.py

ENTRYPOINT ["python", "trace_validator.py"]
