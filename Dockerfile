# Stage 1: Build frontend
FROM node:22-alpine AS frontend-build
WORKDIR /app/frontend
COPY frontend/package.json frontend/package-lock.json ./
# npm's optional advisory inventory POST can be disabled for private builds.
# This does not change locked dependency installation or CI's audit settings.
ARG NPM_CONFIG_AUDIT=true
RUN npm ci
COPY frontend/ ./
RUN npm run build

# Stage 2: Build Python environment and issue package-bound evidence attestation
FROM python:3.12-slim AS attestation-build
ARG SOURCE_REVISION
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
RUN mkdir -p /opt/uv-python \
    && apt-get update \
    && apt-get install -y --no-install-recommends git \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock .python-version build_hooks.py LICENSE.md ./
COPY stochastic_warfare/ stochastic_warfare/
COPY api/ api/
COPY data/ data/
RUN uv sync --locked --extra api --no-dev
COPY . /src/
RUN git config --global --add safe.directory /src \
    && PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/src /app/.venv/bin/python -B \
        /src/scripts/issue_packaged_evidence_attestation.py \
        --repository-root /src \
        --staged-root /app \
        --expected-commit "${SOURCE_REVISION:?SOURCE_REVISION must be a 40-character lowercase Git commit}" \
        --artifact-layout application-tree

# Stage 3: Final no-Git, no-docs runtime image
FROM python:3.12-slim
ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    PYTHONDONTWRITEBYTECODE=1
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
COPY --from=attestation-build /opt/uv-python /opt/uv-python
COPY --from=attestation-build /app /app
COPY --from=frontend-build /app/frontend/dist frontend/dist/
RUN test ! -e /app/.git && test ! -e /app/docs && test ! -e /app/tests
EXPOSE 8000
CMD ["uv", "run", "--no-sync", "python", "-m", "api"]
