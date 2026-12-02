# Image for any container hosting (Bothost, Oracle Cloud, VPS, Fly, HF Spaces).
FROM python:3.11-slim

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY bot.py .

ENV PORT=8080 \
    PYTHONUNBUFFERED=1

EXPOSE 8080

# Default: long polling (no domain or TLS needed).
# For a host with an HTTPS domain, run: python bot.py --webhook (set WEBHOOK_URL).
CMD ["python", "-u", "bot.py"]
