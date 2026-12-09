# 执行宝 v0.7.21 Dockerfile (示例律师 00:51 严令 G7 部署基线)
# 一键迁移: docker compose up -d
FROM python:3.11-slim

ENV PYTHONIOENCODING=utf-8 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000 \
    ZHXB_ENV=production

WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./app/
COPY tools/ ./tools/
COPY config/ ./config/
# v0.8.0:静态页面在 app/static/(COPY app/ 已带入),根目录无 static/,删除错误的 COPY static/

RUN mkdir -p /app/app/data && chmod 755 /app/app/data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
  CMD curl -fs http://127.0.0.1:8000/health || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
