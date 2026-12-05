package main

import (
	"encoding/json"
	"errors"
	"log"
	"log/slog"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/prometheus/client_golang/prometheus/promhttp"
)

const (
	defaultForwardTimeout = 10 * time.Second
	requestReadTimeout    = 15 * time.Second
	responseWriteMargin   = 5 * time.Second
	maxForwardTimeout     = time.Duration(1<<63-1) - requestReadTimeout - responseWriteMargin
)

func main() {
	forwardURL := strings.TrimSpace(os.Getenv("ALERT_WEBHOOK_FORWARD_URL"))
	if forwardURL != "" {
		target, err := url.Parse(forwardURL)
		if err != nil || target.Hostname() == "" || target.User != nil ||
			(target.Scheme != "http" && target.Scheme != "https") {
			log.Fatal("ALERT_WEBHOOK_FORWARD_URL 必须是有效的 HTTP(S) URL")
		}
	}

	forwardTimeout, err := parseForwardTimeout(os.Getenv("ALERT_WEBHOOK_TIMEOUT_SECONDS"))
	if err != nil {
		log.Fatal(err)
	}
	logLevel, err := parseLogLevel(os.Getenv("LOG_LEVEL"))
	if err != nil {
		log.Fatal("LOG_LEVEL 无效")
	}
	eventLogger := slog.New(slog.NewJSONHandler(os.Stdout, &slog.HandlerOptions{Level: logLevel}))
	authorization := strings.TrimSpace(os.Getenv("ALERT_WEBHOOK_AUTHORIZATION"))
	g, registry := newGateway(forwardURL, authorization, forwardTimeout, eventLogger)

	mux := http.NewServeMux()
	mux.HandleFunc("GET /health", g.health)
	mux.HandleFunc("GET /status", g.status)
	mux.HandleFunc("POST /alerts", g.receiveAlerts)
	mux.Handle("GET /metrics", promhttp.HandlerFor(registry, promhttp.HandlerOpts{}))

	listenAddr := strings.TrimSpace(os.Getenv("ALERT_WEBHOOK_LISTEN_ADDR"))
	if listenAddr == "" {
		listenAddr = "127.0.0.1:8091"
	}

	server := &http.Server{
		Addr:              listenAddr,
		Handler:           mux,
		ReadHeaderTimeout: 5 * time.Second,
		ReadTimeout:       requestReadTimeout,
		WriteTimeout:      requestReadTimeout + forwardTimeout + responseWriteMargin,
	}
	log.Printf("监听 http://%s", server.Addr)
	log.Fatal(server.ListenAndServe())
}

func parseForwardTimeout(raw string) (time.Duration, error) {
	raw = strings.TrimSpace(raw)
	if raw == "" {
		return defaultForwardTimeout, nil
	}
	seconds, err := strconv.ParseFloat(raw, 64)
	if err == nil && seconds >= 1e-9 && seconds < maxForwardTimeout.Seconds() {
		return time.Duration(seconds * float64(time.Second)), nil
	}
	return 0, errors.New("ALERT_WEBHOOK_TIMEOUT_SECONDS 必须是可表示的正数秒")
}

func parseLogLevel(raw string) (slog.Level, error) {
	value := strings.ToUpper(strings.TrimSpace(raw))
	switch value {
	case "":
		return slog.LevelInfo, nil
	case "WARNING", "NOTSET":
		return slog.LevelWarn, nil
	case "FATAL", "CRITICAL":
		return slog.LevelError + 4, nil
	}
	var level slog.Level
	err := level.UnmarshalText([]byte(value))
	return level, err
}

func writeJSON(w http.ResponseWriter, code int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	if err := json.NewEncoder(w).Encode(value); err != nil {
		log.Print("写入响应失败")
	}
}
