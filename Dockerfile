# Use official Python runtime as a parent image
FROM python:3.11-slim

# Set environment variables
ENV PYTHONDONTWRITEBYTECODE 1
ENV PYTHONUNBUFFERED 1
ENV TZ=Asia/Shanghai
ENV WEB_PORT=18050

# Set work directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc \
    && rm -rf /var/lib/apt/lists/*

# Install python dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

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
