# Compile the versioned upstream age module with Go's checksum database enabled.
FROM --platform=$BUILDPLATFORM golang:1.26-bookworm AS age-builder
ARG TARGETOS
ARG TARGETARCH
ARG AGE_VERSION=v1.4.0
RUN CGO_ENABLED=0 GOOS=$TARGETOS GOARCH=$TARGETARCH GOTOOLCHAIN=auto GOSUMDB=sum.golang.org \
    go install filippo.io/age/cmd/age@${AGE_VERSION} filippo.io/age/cmd/age-keygen@${AGE_VERSION} \
    && mkdir /out \
    && find /go/bin -type f \( -name age -o -name age-keygen \) -exec cp '{}' /out/ ';'
FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=age-builder /out/age /out/age-keygen /usr/local/bin/
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY backup.py migrate_legacy.py .
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
ENTRYPOINT ["python", "/app/backup.py"]
CMD ["backup"]
