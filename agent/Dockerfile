# Multi-stage build — final image is ~8 MB (scratch + static binary)
FROM golang:1.21-alpine AS builder
WORKDIR /build
COPY go.mod .
COPY main.go .
RUN CGO_ENABLED=0 GOOS=linux go build -ldflags="-s -w" -o cloudfs-agent .

FROM scratch
COPY --from=builder /build/cloudfs-agent /cloudfs-agent
EXPOSE 8765 8766
# Inside a container the agent must listen on the container's interface:
#   docker run -p 8766:8766 -v /data:/data:ro -v /etc/cloudfs:/etc/cloudfs:ro IMAGE \
#     --token "$TOKEN" --root /data --bind 0.0.0.0 --port 8766 \
#     --tls --cert /etc/cloudfs/cert.pem --key /etc/cloudfs/key.pem
# (or --allow-plaintext instead of --tls when publishing on -p 127.0.0.1:...).
ENTRYPOINT ["/cloudfs-agent"]
