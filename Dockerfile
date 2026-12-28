# Elpio image. Runs `elpio operator` (kopf) by default; the same image also
# serves the admission webhook and the management API (the `server` extra).
FROM python:3.12-slim AS build

WORKDIR /app

# The versions of uv.lock, the ones that are tried before a release.
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /usr/local/bin/uv
ENV UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY deploy ./deploy
RUN uv sync --frozen --no-dev --no-editable --extra server

FROM python:3.12-slim

WORKDIR /app

COPY --from=build /app/.venv ./.venv
ENV PATH=/app/.venv/bin:$PATH

# Non-root.
RUN useradd --create-home --uid 10001 elpio
USER 10001

ENTRYPOINT ["elpio"]
CMD ["operator"]
