FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
# 技能认证文件目录：把平台下载的 <hash>.txt 放到仓库根目录 aligenie/ 下，随镜像进入 DATA_DIR/aligenie
COPY aligenie /app/data/aligenie

# 非 root 运行；数据目录需可写（挂载持久卷或使用平台数据库）
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/data/aligenie \
    && chown -R appuser:appuser /app
USER appuser

ENV DATA_DIR=/app/data
EXPOSE 8000

# Orkestr/PaaS 会注入 PORT；本地默认 8000
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*' --workers 1"]
