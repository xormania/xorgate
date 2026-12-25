# syntax=docker/dockerfile:1
# Build with a trusted Xorchestrate checkout and a named local xcontracts context.
FROM python:3.13-slim-trixie
RUN apt-get update && apt-get install -y --no-install-recommends libpq5 ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=xcontracts pyproject.toml README.md LICENSE NOTICE /build/contracts/
COPY --from=xcontracts xcontracts/ /build/contracts/xcontracts/
COPY pyproject.toml /build/worker/
COPY xorchestrate/ /build/worker/xorchestrate/
RUN pip install --no-cache-dir /build/contracts '/build/worker[communications]' \
    && xo worker --help >/dev/null && rm -rf /build
ENV HOME=/tmp
WORKDIR /workspace
# Add the project's selected harness and toolchain in a derived image.
