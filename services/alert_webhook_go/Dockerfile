FROM golang:1.27.4-alpine3.24 AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY main.go webhook.go ./
RUN CGO_ENABLED=0 go build -trimpath -o /out/alert-webhook .

FROM alpine:3.24
RUN apk add --no-cache ca-certificates
COPY --from=build /out/alert-webhook /usr/local/bin/alert-webhook
ENV ALERT_WEBHOOK_LISTEN_ADDR=0.0.0.0:8090
ENTRYPOINT ["/usr/local/bin/alert-webhook"]