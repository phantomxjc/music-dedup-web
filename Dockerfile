# ===== 构建阶段 =====
FROM python:3.12-slim AS builder
WORKDIR /build
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

# ===== 运行阶段 =====
FROM python:3.12-slim
LABEL maintainer="music-dedup"
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    && rm -rf /var/lib/apt/lists/*
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    HOST=0.0.0.0 PORT=8000
WORKDIR /app
COPY --from=builder /install /usr/local
COPY . .
RUN mkdir -p /music /app/data/cache && chmod -R a+rw /app/data 2>/dev/null || true
EXPOSE 8000
VOLUME ["/music"]
CMD ["python", "app.py"]
