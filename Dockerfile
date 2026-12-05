# Use official Python runtime as a parent image
FROM python:3.11-slim

ARG APT_MIRROR=https://mirrors.cloud.tencent.com
ARG PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV TZ=Asia/Shanghai
ENV WEB_PORT=18050

# Set work directory
WORKDIR /app

# Switch apt mirror if present and install system dependencies
RUN if [ -f /etc/apt/sources.list.d/debian.sources ]; then \
        sed -i "s|http://deb.debian.org|${APT_MIRROR}|g; s|https://deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Install python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir --retries 3 --timeout 30 --index-url "${PIP_INDEX_URL}" -r requirements.txt

# Copy project
COPY . .

# Create logs directory
RUN mkdir -p logs

# Expose port (can be overridden by WEB_PORT env var)
EXPOSE ${WEB_PORT}

# Container healthcheck
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; port = os.getenv('WEB_PORT', '18050'); urllib.request.urlopen('http://127.0.0.1:' + port + '/health', timeout=3)"]

# Default command (can be overridden in docker-compose)
CMD uvicorn app.main:app --host 0.0.0.0 --port ${WEB_PORT}
