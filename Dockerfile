FROM python:3.11-slim AS data-bundle
WORKDIR /bundle
RUN apt-get update \
    && apt-get install -y --no-install-recommends zstd \
    && rm -rf /var/lib/apt/lists/*
COPY backend/data_bundle.json ./data_bundle.json
COPY tools/data_bundle.py ./data_bundle.py
RUN python3 ./data_bundle.py fetch --manifest ./data_bundle.json --dest /data

FROM rust:1-slim-bookworm AS rust-engine
WORKDIR /build
COPY rust/bike_routing_core/Cargo.toml rust/bike_routing_core/Cargo.lock ./
COPY rust/bike_routing_core/src ./src
RUN cargo build --release --locked --features python

FROM python:3.11-slim

WORKDIR /app

# Install system dependencies if required
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    && rm -rf /var/lib/apt/lists/*

# Copy and install dependencies
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# Install compiled Rust PyO3 routing engine
COPY --from=rust-engine /build/target/release/libbike_routing_core.so /usr/local/lib/python3.11/site-packages/bike_routing_core.so

# Copy the backend source files and verified Front Range data bundle
COPY backend/ ./backend/
COPY --from=data-bundle /data/ ./backend/

RUN groupadd -r -g 10001 appuser && useradd -r -u 10001 -g appuser -s /sbin/nologin appuser \
    && chown -R appuser:appuser /app

USER 10001:10001

# Expose internal port
EXPOSE 3001

# Run the Flask app
CMD ["python", "backend/app.py"]
