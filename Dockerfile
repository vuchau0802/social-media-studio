FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .
RUN python -m pip install --no-cache-dir -r requirements.txt

RUN groupadd --gid 10001 studio \
    && useradd --uid 10001 --gid studio --create-home studio \
    && mkdir /data \
    && chown studio:studio /data

COPY app/ ./app/
COPY scripts/ ./scripts/
COPY tests/ ./tests/
COPY main.py .

USER studio

EXPOSE 8000

CMD ["python", "-m", "uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-proxy-headers"]
