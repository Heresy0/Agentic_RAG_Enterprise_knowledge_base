package main

import (
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/prometheus/client_golang/prometheus/promhttp"
)

func TestInvalidAlertsDoNotChangeCounters(t *testing.T) {
	cases := []struct {
		name string
		body string
	}{
		{name: "malformed JSON", body: "{"},
		{name: "null alerts", body: `{"alerts":null}`},
		{name: "non-array alerts", body: `{"alerts":"not-a-list"}`},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			logs := &bytes.Buffer{}
			g, _ := newGateway("", "", defaultForwardTimeout, slog.New(slog.NewJSONHandler(logs, nil)))
			request := httptest.NewRequest(http.MethodPost, "/alerts", strings.NewReader(tc.body))
			response := httptest.NewRecorder()

			g.receiveAlerts(response, request)

			if response.Code != http.StatusUnprocessableEntity {
				t.Fatalf("status = %d, want %d", response.Code, http.StatusUnprocessableEntity)
			}
			if g.receivedGroups != 0 || g.receivedAlerts != 0 {
				t.Fatalf("counts changed after rejection: groups = %d, alerts = %d", g.receivedGroups, g.receivedAlerts)
			}
			if logs.Len() != 0 {
				t.Fatal("rejected request produced an alert event")
			}
		})
	}
}

func TestParseForwardTimeout(t *testing.T) {
	cases := []struct {
		name  string
		input string
		want  time.Duration
	}{
		{name: "default", want: 10 * time.Second},
		{name: "blank", input: " \t ", want: 10 * time.Second},
		{name: "fractional seconds", input: " 1.25 ", want: 1250 * time.Millisecond},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			timeout, err := parseForwardTimeout(tc.input)
			if err != nil || timeout != tc.want {
				t.Fatalf("parseForwardTimeout(%q) = %v, %v, want %v", tc.input, timeout, err, tc.want)
			}
		})
	}

	for _, invalid := range []string{"0", "-1", "NaN", "Inf", "1e20", "invalid"} {
		t.Run("reject "+invalid, func(t *testing.T) {
			if _, err := parseForwardTimeout(invalid); err == nil {
				t.Fatalf("parseForwardTimeout(%q) accepted an invalid timeout", invalid)
			}
		})
	}
}

type alertRoundTripper func(*http.Request) (*http.Response, error)

func (rt alertRoundTripper) RoundTrip(request *http.Request) (*http.Response, error) {
	return rt(request)
}

func TestAlertDeliveryContract(t *testing.T) {
	const auth = "Bearer private-auth-value"
	const transportMessage = "private-upstream-transport-error"
	const payload = `{"status":"private-notification-status","alerts":[{"status":"firing","labels":{"severity":"warning","tenant_id":"private-tenant-id"},"annotations":{"description":"private-alert-description"}}]}`
	const forwardURL = "https://example.invalid/alerts?token=private-upstream-key"
	cases := []struct {
		name           string
		upstreamStatus int
		upstreamError  error
		status         int
		event          string
		outcome        string
	}{
		{
			name:    "local receiver",
			status:  http.StatusOK,
			event:   "alert.notification.received",
			outcome: "accepted",
		},
		{
			name:           "forwarded",
			upstreamStatus: http.StatusCreated,
			status:         http.StatusOK,
			event:          "alert.notification.forwarded",
			outcome:        "forwarded",
		},
		{
			name:           "upstream rejection",
			upstreamStatus: http.StatusServiceUnavailable,
			status:         http.StatusBadGateway,
			event:          "alert.notification.forward_failed",
			outcome:        "failed",
		},
		{
			name:          "transport error",
			upstreamError: errors.New(transportMessage),
			status:        http.StatusBadGateway,
			event:         "alert.notification.forward_failed",
			outcome:       "failed",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			forwarding := tc.upstreamStatus != 0 || tc.upstreamError != nil
			target := ""
			if forwarding {
				target = forwardURL
			}
			logs := &bytes.Buffer{}
			timeout, err := parseForwardTimeout("1.25")
			if err != nil {
				t.Fatal(err)
			}
			g, registry := newGateway(target, auth, timeout, slog.New(slog.NewJSONHandler(logs, nil)))
			if g.client.Timeout != timeout {
				t.Fatalf("HTTP client timeout = %v, want %v", g.client.Timeout, timeout)
			}
			forwardAttempted := false
			g.client.Transport = alertRoundTripper(func(request *http.Request) (*http.Response, error) {
				forwardAttempted = true
				if request.Method != http.MethodPost || request.URL.String() != forwardURL {
					t.Error("unexpected upstream request")
				}
				if request.Header.Get("Authorization") != auth || request.Header.Get("Content-Type") != "application/json" {
					t.Error("forwarding did not preserve configured headers")
				}
				defer request.Body.Close()
				body, err := io.ReadAll(request.Body)
				if err != nil || string(body) != payload {
					t.Error("forwarding did not preserve the alert payload")
				}
				if _, ok := request.Context().Deadline(); !ok {
					t.Error("upstream request has no deadline")
				}
				if tc.upstreamError != nil {
					return nil, tc.upstreamError
				}
				return &http.Response{
					StatusCode: tc.upstreamStatus,
					Body:       io.NopCloser(strings.NewReader("private-upstream-response")),
				}, nil
			})

			request := httptest.NewRequest(http.MethodPost, "/alerts", strings.NewReader(payload))
			response := httptest.NewRecorder()
			g.receiveAlerts(response, request)
			if response.Code != tc.status {
				t.Fatalf("status = %d, want %d", response.Code, tc.status)
			}
			if forwardAttempted != forwarding {
				t.Fatalf("forwarding attempted = %v, want %v", forwardAttempted, forwarding)
			}
			forwardedGroups, failedGroups := 0, 0
			switch tc.outcome {
			case "forwarded":
				forwardedGroups = 1
			case "failed":
				failedGroups = 1
			}
			if tc.status == http.StatusOK {
				var accepted struct {
					Status     string `json:"status"`
					Forwarded  *bool  `json:"forwarded"`
					AlertCount int    `json:"alert_count"`
				}
				decoder := json.NewDecoder(response.Body)
				decoder.DisallowUnknownFields()
				if err := decoder.Decode(&accepted); err != nil {
					t.Fatalf("decode accepted response: %v", err)
				}
				if accepted.Status != "accepted" || accepted.AlertCount != 1 ||
					accepted.Forwarded == nil || *accepted.Forwarded != (forwardedGroups == 1) {
					t.Error("accepted response is missing expected delivery fields")
				}
			}

			statusResponse := httptest.NewRecorder()
			g.status(statusResponse, httptest.NewRequest(http.MethodGet, "/status", nil))
			var snapshot map[string]json.RawMessage
			if err := json.Unmarshal(statusResponse.Body.Bytes(), &snapshot); err != nil || statusResponse.Code != http.StatusOK {
				t.Fatalf("GET /status returned %d, decode error %v", statusResponse.Code, err)
			}
			for key, want := range map[string]int{
				"received_groups":  1,
				"received_alerts":  1,
				"forwarded_groups": forwardedGroups,
				"failed_groups":    failedGroups,
			} {
				var count *int
				if err := json.Unmarshal(snapshot[key], &count); err != nil || count == nil || *count != want {
					t.Errorf("status counter %s = %q, want %d", key, snapshot[key], want)
				}
			}

			metricsResponse := httptest.NewRecorder()
			promhttp.HandlerFor(registry, promhttp.HandlerOpts{}).ServeHTTP(metricsResponse, httptest.NewRequest(http.MethodGet, "/metrics", nil))
			metrics := metricsResponse.Body.String()
			if metricsResponse.Code != http.StatusOK {
				t.Fatalf("GET /metrics returned %d", metricsResponse.Code)
			}
			if !strings.Contains(metrics, `enterprise_alert_webhook_deliveries_total{outcome="`+tc.outcome+`"} 1`+"\n") {
				t.Errorf("delivery counter is missing outcome %q", tc.outcome)
			}
			if !strings.Contains(metrics, `enterprise_alert_webhook_alerts_total{severity="warning",status="firing"} 1`+"\n") {
				t.Error("alert counter is missing bounded severity and status")
			}

			var event struct {
				Event              string `json:"event"`
				NotificationStatus string `json:"notification_status"`
				AlertCount         int    `json:"alert_count"`
				ForwardingEnabled  *bool  `json:"forwarding_enabled"`
				ExternalStatusCode *int   `json:"external_status_code"`
				ErrorType          string `json:"error_type"`
			}
			if err := json.Unmarshal(logs.Bytes(), &event); err != nil {
				t.Fatalf("expected a single structured alert event: %v", err)
			}
			if event.Event != tc.event || event.NotificationStatus != "other" || event.AlertCount != 1 ||
				event.ForwardingEnabled == nil || *event.ForwardingEnabled != forwarding {
				t.Error("structured event is missing expected alert summary fields")
			}
			if tc.event == "alert.notification.forwarded" {
				if event.ExternalStatusCode == nil || *event.ExternalStatusCode != tc.upstreamStatus {
					t.Error("forwarded event is missing the upstream status")
				}
			} else if event.ExternalStatusCode != nil {
				t.Error("a non-forwarded event included an upstream status")
			}
			if tc.upstreamError != nil {
				if event.ErrorType == "" {
					t.Error("transport failure event is missing its error type")
				}
			} else if tc.status == http.StatusBadGateway {
				if event.ErrorType != "HTTPStatusError" {
					t.Error("failed upstream status was not reported as HTTPStatusError")
				}
			} else if event.ErrorType != "" {
				t.Error("successful event included an error type")
			}
			for _, sensitive := range []string{
				auth, "private-auth-value", "private-notification-status",
				"private-alert-description", "private-tenant-id", "private-upstream-key",
				"private-upstream-response", transportMessage,
			} {
				if strings.Contains(logs.String(), sensitive) {
					t.Error("structured event exposed sensitive request or upstream details")
				}
				if strings.Contains(metrics, sensitive) {
					t.Error("metrics exposed sensitive request or upstream details")
				}
			}
		})
	}
}
