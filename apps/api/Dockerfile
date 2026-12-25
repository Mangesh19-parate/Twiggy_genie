FROM python:3.13-slim

WORKDIR /repo
COPY --from=ghcr.io/astral-sh/uv:0.10 /uv /usr/local/bin/uv

COPY twiggy_genie_v1 /repo/twiggy_genie_v1
COPY apps/api/pyproject.toml apps/api/uv.lock apps/api/alembic.ini /repo/apps/api/
WORKDIR /repo/apps/api
RUN uv sync --frozen --no-dev

COPY apps/api/app /repo/apps/api/app
COPY apps/api/migrations /repo/apps/api/migrations
COPY apps/api/scripts /repo/apps/api/scripts

ENV DEMO_MODE=false
ENV ENVIRONMENT=production
EXPOSE 8000

CMD ["sh", "-c", "export MCP_URL=${MCP_URL:-http://127.0.0.1:${PORT:-8000}/mcp} && uv run alembic upgrade head && uv run python scripts/seed.py && uv run uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips=${FORWARDED_ALLOW_IPS:-127.0.0.1,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,100.64.0.0/10}"]
