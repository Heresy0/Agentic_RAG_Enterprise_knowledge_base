FROM golang:1.27.4-alpine3.24 AS build
WORKDIR /src
COPY go.mod ./
COPY auth.go config.go cursor.go erpnext.go main.go models.go projection.go ./
RUN CGO_ENABLED=0 GOTOOLCHAIN=local go build -buildvcs=false -trimpath -o /out/erpnext-adapter .

FROM alpine:3.24
RUN apk add --no-cache ca-certificates \
    && addgroup -S -g 10001 adapter \
    && adduser -S -D -H -u 10001 -G adapter adapter \
    && mkdir -p /app/config/erpnext
WORKDIR /app
COPY --from=build /out/erpnext-adapter /usr/local/bin/erpnext-adapter
ENV ERP_ADAPTER_LISTEN_ADDR=0.0.0.0:8011 \
    ERPNEXT_ADAPTER_CONFIG=/app/config/erpnext/adapter.json
USER 10001:10001
EXPOSE 8011
ENTRYPOINT ["/usr/local/bin/erpnext-adapter"]
