# Railway builds the services from THIS file (seen in the build logs, Nov 2026),
# even though railway.toml names Nixpacks. Every service shares the image and
# picks its own start command; only the whatsapp service sets WHATSAPP_BUILD=1.

# ── the front end: frontend/ builds to frontend/dist, served at /app ──
FROM node:20-slim AS frontend
WORKDIR /frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

# ── the app ──
FROM python:3.12-slim

RUN apt-get update && apt-get install -y \
    tesseract-ocr \
    tesseract-ocr-eng \
    fonts-dejavu-core \
    poppler-utils \
    curl \
    libmagic1 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt requirements-whatsapp.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# The WhatsApp agent's library, only for the whatsapp service: set the
# variable WHATSAPP_BUILD=1 on that service in Railway (Railway passes a
# service's variables to the build when the Dockerfile asks for them with ARG).
# neonize and httpx 0.28.1 go in with --no-deps because supabase 2.9.1 declares
# httpx<0.28 - see requirements-whatsapp.txt for why that is safe.
ARG WHATSAPP_BUILD=0
RUN if [ "$WHATSAPP_BUILD" = "1" ]; then \
      pip install --no-cache-dir -r requirements-whatsapp.txt && \
      pip install --no-cache-dir --no-deps httpx==0.28.1 neonize==0.12.4 ; \
    fi
COPY . .
COPY --from=frontend /frontend/dist ./frontend/dist

EXPOSE 8080
# One worker, as in the Procfile: it is async, and three measured 270MB for no gain.
CMD ["gunicorn", "web.app:app", "--workers", "1", "--worker-class", "uvicorn.workers.UvicornWorker", "--bind", "0.0.0.0:8080", "--timeout", "120"]
