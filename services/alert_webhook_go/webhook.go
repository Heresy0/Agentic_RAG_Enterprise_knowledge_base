package main

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"strings"
	"sync"
	"time"

	"github.com/prometheus/client_golang/prometheus"
)

type gateway struct {
	forwardURL    string
	authorization string
	client        *http.Client
	eventLogger   *slog.Logger

	mu              sync.Mutex
	receivedGroups  int
	receivedAlerts  int
	forwardedGroups int
	failedGroups    int
	lastReceivedAt  *time.Time

	deliveries *prometheus.CounterVec
	alerts     *prometheus.CounterVec
	duration   *prometheus.HistogramVec
}

func newGateway(forwardURL, authorization string, timeout time.Duration, eventLogger *slog.Logger) (*gateway, *prometheus.Registry) {
	g := &gateway{
		forwardURL:    forwardURL,
		authorization: authorization,
		eventLogger:   eventLogger,
		client: &http.Client{
			Timeout: timeout,
			CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
		deliveries: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "enterprise_alert_webhook_deliveries_total",
			Help: "Number of received notification groups by delivery outcome.",
		}, []string{"outcome"}),
		alerts: prometheus.NewCounterVec(prometheus.CounterOpts{
			Name: "enterprise_alert_webhook_alerts_total",
			Help: "Number of received alerts by status and severity.",
		}, []string{"status", "severity"}),
		duration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Name:    "enterprise_alert_webhook_forward_duration_seconds",
			Help:    "Time spent forwarding notification groups.",
			Buckets: []float64{0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 20},
		}, []string{"outcome"}),
	}
	registry := prometheus.NewRegistry()
	registry.MustRegister(g.deliveries, g.alerts, g.duration)
	return g, registry
}

func (g *gateway) health(w http.ResponseWriter, _ *http.Request) {
	writeJSON(w, http.StatusOK, map[string]any{
		"status":             "ok",
		"forwarding_enabled": g.forwardURL != "",
	})
}

func (g *gateway) status(w http.ResponseWriter, _ *http.Request) {
	g.mu.Lock()
	snapshot := map[string]any{
		"status":             "ok",
		"forwarding_enabled": g.forwardURL != "",
		"received_groups":    g.receivedGroups,
		"received_alerts":    g.receivedAlerts,
		"forwarded_groups":   g.forwardedGroups,
		"failed_groups":      g.failedGroups,
		"last_received_at":   g.lastReceivedAt,
	}
	g.mu.Unlock()
	writeJSON(w, http.StatusOK, snapshot)
}

func (g *gateway) receiveAlerts(w http.ResponseWriter, r *http.Request) {
	body, err := io.ReadAll(http.MaxBytesReader(w, r.Body, 1<<20))
	if err != nil {
		code := http.StatusBadRequest
		if _, tooLarge := err.(*http.MaxBytesError); tooLarge {
			code = http.StatusRequestEntityTooLarge
		}
		writeJSON(w, code, map[string]string{"detail": "无法读取请求体"})
		return
	}

	var payload map[string]json.RawMessage
	if err := json.Unmarshal(body, &payload); err != nil || payload == nil {
		writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": "请求体必须是JSON对象"})
		return
	}

	var alerts []json.RawMessage
	if raw, exists := payload["alerts"]; exists {
		if err := json.Unmarshal(raw, &alerts); err != nil || alerts == nil {
			writeJSON(w, http.StatusUnprocessableEntity, map[string]string{"detail": "alerts必须是数组"})
			return
		}
	}

	now := time.Now().UTC()
	g.mu.Lock()
	g.receivedGroups++
	g.receivedAlerts += len(alerts)
	g.lastReceivedAt = &now
	g.mu.Unlock()

	for _, raw := range alerts {
		var alert map[string]any
		_ = json.Unmarshal(raw, &alert)
		labels, _ := alert["labels"].(map[string]any)
		status := boundedLabel(alert["status"], "firing", "resolved")
		severity := boundedLabel(labels["severity"], "critical", "warning", "info")
		g.alerts.WithLabelValues(status, severity).Inc()
	}

	outcome := "accepted"
	event := "alert.notification.received"
	level := slog.LevelInfo
	var notificationStatus any
	_ = json.Unmarshal(payload["status"], &notificationStatus)
	fields := []slog.Attr{
		slog.String("notification_status", boundedLabel(notificationStatus, "firing", "resolved")),
		slog.Int("alert_count", len(alerts)),
		slog.Bool("forwarding_enabled", g.forwardURL != ""),
	}
	forwarded := false
	if g.forwardURL != "" {
		started := time.Now()
		statusCode, forwardErr := g.forward(r, body)
		forwardSeconds := time.Since(started).Seconds()
		forwarded = forwardErr == nil && statusCode >= 200 && statusCode < 300

		g.mu.Lock()
		if forwarded {
			g.forwardedGroups++
			outcome = "forwarded"
			event = "alert.notification.forwarded"
			fields = append(fields, slog.Int("external_status_code", statusCode))
		} else {
			g.failedGroups++
			outcome = "failed"
			event = "alert.notification.forward_failed"
			level = slog.LevelWarn
			errorType := "HTTPStatusError"
			if forwardErr != nil {
				errorType = fmt.Sprintf("%T", forwardErr)
			}
			fields = append(fields, slog.String("error_type", errorType))
		}
		g.mu.Unlock()
		g.duration.WithLabelValues(outcome).Observe(forwardSeconds)
	}

	g.deliveries.WithLabelValues(outcome).Inc()
	g.eventLogger.LogAttrs(r.Context(), level, event, append(fields, slog.String("event", event))...)
	if outcome == "failed" {
		writeJSON(w, http.StatusBadGateway, map[string]string{"detail": "外部告警 Webhook 暂时不可用"})
		return
	}
	writeJSON(w, http.StatusOK, map[string]any{
		"status":      "accepted",
		"forwarded":   forwarded,
		"alert_count": len(alerts),
	})
}

func (g *gateway) forward(incoming *http.Request, body []byte) (int, error) {
	req, err := http.NewRequestWithContext(incoming.Context(), http.MethodPost, g.forwardURL, bytes.NewReader(body))
	if err != nil {
		return 0, err
	}

	req.Header.Set("Content-Type", "application/json")
	if g.authorization != "" {
		req.Header.Set("Authorization", g.authorization)
	}

	response, err := g.client.Do(req)
	if err != nil {
		return 0, err
	}
	defer response.Body.Close()

	return response.StatusCode, nil
}

func boundedLabel(value any, allowed ...string) string {
	label, ok := value.(string)
	if !ok {
		return "unknown"
	}
	label = strings.ToLower(strings.TrimSpace(label))
	if label == "" || label == "unknown" {
		return "unknown"
	}
	for _, candidate := range allowed {
		if label == candidate {
			return label
		}
	}
	return "other"
}
