# Образ для любого контейнерного хостинга (Oracle Cloud, VPS, Fly, HF Spaces).
FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py .

ENV PORT=8080 \
    PYTHONUNBUFFERED=1

EXPOSE 8080

# На VM удобнее long polling (не нужен домен и TLS).
# Для хостинга с HTTPS-доменом: docker run -e WEBHOOK_URL=https://… … bot.py --webhook
CMD ["python", "-u", "bot.py"]
