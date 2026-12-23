# Standalone Dockerized Edge Node for YTC Hybrid Architecture
# Supports CPU and NVIDIA GPU (via NVIDIA Container Toolkit)

FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 \
    DEBIAN_FRONTEND=noninteractive \
    PIP_NO_CACHE_DIR=1

# Install system dependencies: ffmpeg, ffprobe, curl, git
RUN apt-get update && apt-get install -y --no-install-recommends \
    ffmpeg \
    curl \
    ca-certificates \
    libgl1 \
    libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY packages/ytc_protocol /src/ytc_protocol
COPY packages/ytc_edge /src/ytc_edge
COPY packages/ytc_backends /src/ytc_backends
RUN pip install /src/ytc_protocol /src/ytc_edge "/src/ytc_backends[media]" && rm -rf /src /tmp/*

COPY docker/edge_node/entrypoint.sh /usr/local/bin/ytc-entrypoint
RUN chmod 0755 /usr/local/bin/ytc-entrypoint && useradd --create-home --uid 10001 ytc \
 && mkdir -p /home/ytc/.config/ytclipper && chown -R ytc /home/ytc
USER ytc
ENV HOME=/home/ytc
# Identity keys, the device token (0600) and job state live here: always mount a volume.
VOLUME /home/ytc/.config/ytclipper
ENTRYPOINT ["ytc-entrypoint"]
CMD ["run"]
