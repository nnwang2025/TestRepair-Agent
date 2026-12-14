# MiniDevAgent — Python 仓库自主工程执行
# 多阶段构建：builder 安装依赖 → runtime 运行服务

FROM python:3.12-slim AS builder

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# ── Runtime ──────────────────────────────────────────────────────

FROM python:3.12-slim AS runtime

LABEL org.opencontainers.image.title="MiniDevAgent"
LABEL org.opencontainers.image.description="Adaptive engineering agent for trusted Python repositories"
LABEL org.opencontainers.image.version="0.6.0"

RUN groupadd -r agent && useradd -r -g agent agent

WORKDIR /app

# Copy dependencies from builder
COPY --from=builder /usr/local/lib/python3.12/site-packages /usr/local/lib/python3.12/site-packages
COPY --from=builder /usr/local/bin /usr/local/bin

# Copy application code
COPY src/ ./src/
COPY config/ ./config/
COPY demo_project/ ./demo_project/
COPY LICENSE THIRD_PARTY_NOTICES.md ./

RUN chown -R agent:agent /app
USER agent

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/health')" || exit 1

CMD ["python", "-m", "uvicorn", "src.api.app:app", "--host", "0.0.0.0", "--port", "8000"]
