FROM golang:1.27.4-alpine3.24 AS build
WORKDIR /src
ENV CGO_ENABLED=0 GOTOOLCHAIN=local
COPY go.mod go.sum ./
RUN go mod download
COPY *.go ./
RUN go build -mod=readonly -buildvcs=false -trimpath -o /out/vector-sync-worker .

FROM alpine:3.24
RUN apk add --no-cache ca-certificates \
    && addgroup -S -g 10001 worker \
    && adduser -S -D -H -u 10001 -G worker worker
COPY --from=build /out/vector-sync-worker /usr/local/bin/vector-sync-worker
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/vector-sync-worker"]
