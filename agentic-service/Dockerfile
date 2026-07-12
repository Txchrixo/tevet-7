# Dockerfile — Tevet-7 Agentic Service (FastAPI backend)
#
# Build:
#   docker build -t tevet7-backend ./agentic-service
#
# Run:
#   docker run -p 8001:8001 --env-file ./agentic-service/.env tevet7-backend
#
# Health check:
#   curl http://localhost:8001/health

FROM python:3.12-slim

# Prevent Python from writing .pyc files and buffering stdout/stderr — both
# useful in containerized environments where logs go straight to docker logs.
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

# Install dependencies first to leverage Docker's layer cache. Copying just
# requirements.txt means a code change does NOT invalidate the pip install
# layer, which is the slowest step in the build.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Copy the rest of the application code.
COPY . .

# Expose the FastAPI port. Hosting platforms (Railway, Render, ...) inject
# the port to listen on as $PORT; locally it defaults to 8001.
EXPOSE 8001

# Run the ASGI app with uvicorn, single worker (the rate limiter and caches
# are per-process). Listens on IPv4 by default. Railway environments created
# before 16 Oct 2025 resolve private service names to IPv6 only: set
# HOST=:: there.
CMD ["sh", "-c", "exec uvicorn app.main:app --host ${HOST:-0.0.0.0} --port ${PORT:-8001}"]
