FROM alpine:3.21

ARG TARGETARCH
ARG BAIDUPCS_VERSION=v4.0.2
ARG SEVENZIP_VERSION=24.09
ARG SEVENZIP_TAG=2409
ARG GITHUB_MIRROR=

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai

RUN apk add --no-cache \
      python3 \
      py3-pip \
      py3-fastapi \
      py3-httpx \
      py3-pydantic \
      7zip \
      curl \
      unzip \
      tar \
      xz \
      ca-certificates \
      tzdata && \
    pip3 install --no-cache-dir --break-system-packages uvicorn && \
    ARCH="${TARGETARCH:-amd64}" && \
    Z7_ARCH="$( [ "$ARCH" = "arm64" ] && echo "arm64" || echo "x64" )" && \
    curl -fsSL "${GITHUB_MIRROR}https://github.com/qjfoidnh/BaiduPCS-Go/releases/download/${BAIDUPCS_VERSION}/BaiduPCS-Go-${BAIDUPCS_VERSION}-linux-${ARCH}.zip" -o /tmp/pcs.zip && \
    unzip -q /tmp/pcs.zip -d /tmp/pcs && \
    find /tmp/pcs -type f -name BaiduPCS-Go -exec mv {} /usr/local/bin/BaiduPCS-Go \; && \
    chmod +x /usr/local/bin/BaiduPCS-Go && \
    (curl -fsSL "${GITHUB_MIRROR}https://github.com/ip7z/7zip/releases/download/${SEVENZIP_VERSION}/7z${SEVENZIP_TAG}-linux-${Z7_ARCH}.tar.xz" -o /tmp/7z.tar.xz && \
      tar -xJf /tmp/7z.tar.xz -C /tmp 7zzs && \
      mv /tmp/7zzs /usr/local/bin/7zzs && chmod +x /usr/local/bin/7zzs || true) && \
    rm -rf /tmp/pcs /tmp/pcs.zip /tmp/7z.tar.xz /root/.cache

WORKDIR /app
COPY app ./app
COPY static ./static

RUN mkdir -p /app/state /data/ps5 && chmod 777 /app/state

EXPOSE 18550

CMD ["python3", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "18550"]
