# syntax=docker/dockerfile:1
FROM debian:bookworm-slim AS tailscale
ARG TARGETARCH
ARG TAILSCALE_VERSION=1.106.4
# From https://pkgs.tailscale.com/stable/tailscale_<version>_<arch>.tgz.sha256
ARG TAILSCALE_SHA256_amd64=b2ed0c7b6109669d690ceef57e9112a0fc24f45c5cafacdc2ae999a91d1050f1
ARG TAILSCALE_SHA256_arm64=60f9338104b1fef6cb1a9bfc2343ada46af245f31ec725851df267b8fa4d987d
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl && \
    curl -fsSLo /tmp/tailscale.tgz \
        "https://pkgs.tailscale.com/stable/tailscale_${TAILSCALE_VERSION}_${TARGETARCH}.tgz" && \
    eval "SHA256=\$TAILSCALE_SHA256_${TARGETARCH}" && \
    echo "${SHA256}  /tmp/tailscale.tgz" | sha256sum -c - && \
    tar -xzf /tmp/tailscale.tgz -C /tmp && \
    mv "/tmp/tailscale_${TAILSCALE_VERSION}_${TARGETARCH}/tailscale" \
       "/tmp/tailscale_${TAILSCALE_VERSION}_${TARGETARCH}/tailscaled" /usr/local/bin/

FROM python:3.11-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends iproute2 iptables && rm -rf /var/lib/apt/lists/*
COPY --from=tailscale /usr/local/bin/tailscale /usr/local/bin/tailscaled /usr/local/bin/
COPY app/main.py /opt/flightos/main.py
ENV TS_STATE_DIR=/var/lib/tailscale TS_WEB_PORT=8075 PYTHONUNBUFFERED=1

ARG VERSION=0.0.0
ARG TAILSCALE_VERSION=1.106.4
ENV FLIGHTOS_EXTENSION_VERSION=${VERSION}
# tailscaled sets up tailscale0, its routes and firewall rules in the host's network namespace
LABEL version="${VERSION}" \
      type="tool" \
      tags='["communication","network","vpn","remote-access"]' \
      authors='[{"name":"Wingxtra Aerospace Ltd.","email":"hello@wingxtra.com"}]' \
      company='{"name":"Wingxtra Aerospace Ltd.","about":"Tailscale remote access for FlightOS","email":"hello@wingxtra.com"}' \
      readme="https://raw.githubusercontent.com/Wingxtra-Aerospace/flightos-tailscale/main/README.md" \
      links='{"github":"https://github.com/Wingxtra-Aerospace/flightos-tailscale","website":"https://tailscale.com"}' \
      org.opencontainers.image.title="Tailscale" \
      org.opencontainers.image.description="Reach a FlightOS vehicle from anywhere through Tailscale ${TAILSCALE_VERSION}" \
      org.opencontainers.image.source="https://github.com/Wingxtra-Aerospace/flightos-tailscale" \
      permissions='{"ExposedPorts":{"8075/tcp":{}},"HostConfig":{"NetworkMode":"host","CapAdd":["NET_ADMIN","NET_RAW"],"Devices":[{"PathOnHost":"/dev/net/tun","PathInContainer":"/dev/net/tun","CgroupPermissions":"rwm"}],"Binds":["/usr/blueos/extensions/wingxtra-tailscale:/var/lib/tailscale"],"RestartPolicy":{"Name":"unless-stopped"}}}'
EXPOSE 8075
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8075/health', timeout=2)" || exit 1
CMD ["python", "/opt/flightos/main.py"]
