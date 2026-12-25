FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2 AS build
RUN pip install --no-cache-dir uv==0.9.11
WORKDIR /src
COPY pyproject.toml uv.lock ./
COPY src ./src
ENV UV_PROJECT_ENVIRONMENT=/opt/pem UV_PYTHON_DOWNLOADS=never UV_LINK_MODE=copy UV_COMPILE_BYTECODE=1
RUN uv sync --locked --no-dev --no-editable

FROM python:3.12-slim-bookworm@sha256:632b142d1919e68b62ff253ce73cec78dc0ea7ae7809f096f50e36311ac3d0b2
COPY --from=build /opt/pem /opt/pem
COPY deploy/container/setup.sh /usr/local/bin/pem-setup
ENV PATH=/opt/pem/bin:/usr/local/bin:/usr/bin:/bin PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 MALLOC_ARENA_MAX=2
ARG PEM_BUILD=
ENV PEM_BUILD=$PEM_BUILD
LABEL org.opencontainers.image.revision=$PEM_BUILD
USER 65534:65534
