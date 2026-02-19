FROM python:3.11-slim

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY api_proxy.py .

# 默认配置（可通过环境变量或挂载覆盖）
ENV TARGET_API_BASE="http://host.docker.internal:11434/v1"

EXPOSE 8080

CMD ["python", "api_proxy.py"]