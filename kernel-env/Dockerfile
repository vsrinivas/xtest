FROM rust:1-bookworm AS builder

RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    libclang-dev \
    protobuf-compiler \
    libprotobuf-dev \
    pkg-config \
    libssl-dev \
    git \
    && rm -rf /var/lib/apt/lists/*

RUN git clone --depth 1 https://github.com/facebookexperimental/semcode.git /src/semcode
WORKDIR /src/semcode
RUN cargo build --release --bin semcode-index --bin semcode-mcp --bin semcode

FROM python:3.12-slim-bookworm

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    ca-certificates \
    curl \
    libssl3 \
    && rm -rf /var/lib/apt/lists/* \
    && git config --system --add safe.directory '*'

COPY --from=builder /src/semcode/target/release/semcode-index /usr/local/bin/semcode-index
COPY --from=builder /src/semcode/target/release/semcode-mcp /usr/local/bin/semcode-mcp
COPY --from=builder /src/semcode/target/release/semcode /usr/local/bin/semcode

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

COPY kernel_mcp_noui.py /app/kernel_mcp_noui.py
COPY entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh

EXPOSE 8765
ENTRYPOINT ["/app/entrypoint.sh"]
