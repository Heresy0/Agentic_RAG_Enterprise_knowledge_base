package main

import (
	"encoding/json"
	"io"
	"mime"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

const (
	workOrderContextPath        = "/v1/work-orders/WO-DEMO-001/context"
	invalidWorkOrderContextPath = "/v1/work-orders/WO%20DEMO/context"
)

func TestWorkOrderContextReadsERPNext(t *testing.T) {
	var calls int
	client := newERPClient(sampleERPConfig(t))
	client.httpClient.Transport = testTransport(func(r *http.Request) (*http.Response, error) {
		calls++
		if r.Method != http.MethodGet || r.URL.EscapedPath() != "/api/resource/Work%20Order/WO-DEMO-001" {
			t.Fatalf("unexpected ERPNext request: %s %s", r.Method, r.URL.EscapedPath())
		}
		if r.Header.Get("Authorization") != "token erp-api-test-key:erp-api-test-secret" {
			t.Fatal("ERPNext request did not use the configured token")
		}
		return &http.Response{
			StatusCode: http.StatusOK,
			Header:     http.Header{"Content-Type": {"application/json"}},
			Body:       io.NopCloser(strings.NewReader(sampleERPWorkOrderBody)),
		}, nil
	})

	request := authorizedWorkOrderContextRequest(workOrderContextPath)
	request.Header.Set("X-MES-Plants", "SECOND-PLANT,DEMO-PLANT")
	response := requestWorkOrderContext(t, client, testWorkOrderContextAuth(t), request, http.StatusOK)
	if calls != 1 {
		t.Errorf("ERPNext requests = %d, want 1", calls)
	}
	mediaType, _, err := mime.ParseMediaType(response.Header.Get("Content-Type"))
	if err != nil || mediaType != "application/json" {
		t.Fatalf("Content-Type = %q, want application/json", response.Header.Get("Content-Type"))
	}
	var fields map[string]json.RawMessage
	if err := json.NewDecoder(response.Body).Decode(&fields); err != nil {
		t.Fatalf("decode work order: %v", err)
	}
	want := map[string]string{
		"schema_version":         `"work-order-v1"`,
		"source_system_id":       `"erpnext-test"`,
		"tenant_id":              `"` + sampleERPTenant + `"`,
		"plant_code":             `"DEMO-PLANT"`,
		"work_order_id":          `"WO-DEMO-001"`,
		"source_record_id":       `"WO-DEMO-001"`,
		"product_model":          `"DEMO-MODEL"`,
		"operation_code":         "null",
		"route_revision":         "null",
		"batch_no":               "null",
		"actual_started_at":      "null",
		"actual_start_precision": "null",
		"reported_at":            "null",
		"status":                 `"Not Started"`,
		"change_notice_refs":     "[]",
		"source_revision":        `"` + sampleERPWorkOrderRevision + `"`,
		"source_updated_at":      `"2026-12-03T08:00:00+08:00"`,
	}
	if len(fields) != len(want) {
		t.Errorf("work order has %d JSON fields, want %d", len(fields), len(want))
	}
	for key, expected := range want {
		if value, exists := fields[key]; !exists || string(value) != expected {
			t.Errorf("JSON field %q = %s (present: %v), want %s", key, value, exists, expected)
		}
	}
}

func TestWorkOrderContextRejectsInvalidIDBeforeERPNext(t *testing.T) {
	request := authorizedWorkOrderContextRequest(invalidWorkOrderContextPath)
	requestWorkOrderContext(t, workOrderClientWithoutERPNext(t), testWorkOrderContextAuth(t), request, http.StatusUnprocessableEntity)
}

func TestWorkOrderContextRequiresERPNextClient(t *testing.T) {
	request := authorizedWorkOrderContextRequest(workOrderContextPath)
	requestWorkOrderContext(t, nil, testWorkOrderContextAuth(t), request, http.StatusServiceUnavailable)
}

func TestWorkOrderContextRequiresSourceAuth(t *testing.T) {
	request := authorizedWorkOrderContextRequest(workOrderContextPath)
	requestWorkOrderContext(t, workOrderClientWithoutERPNext(t), nil, request, http.StatusServiceUnavailable)
}

func TestWorkOrderContextRejectsUnauthorizedRequestsBeforeERPNext(t *testing.T) {
	tests := []struct {
		name       string
		path       string
		header     string
		value      string
		wantStatus int
	}{
		{"missing token", workOrderContextPath, "Authorization", "", http.StatusUnauthorized},
		{"invalid token", workOrderContextPath, "Authorization", "Bearer wrong-token", http.StatusUnauthorized},
		{"missing tenant", workOrderContextPath, "X-MES-Tenant", "", http.StatusNotFound},
		{"wrong tenant", workOrderContextPath, "X-MES-Tenant", "22222222-2222-4222-8222-222222222222", http.StatusNotFound},
		{"missing plants", workOrderContextPath, "X-MES-Plants", "", http.StatusNotFound},
		{"one plant outside allowlist", workOrderContextPath, "X-MES-Plants", "DEMO-PLANT,OUTSIDE-PLANT", http.StatusNotFound},
		{"invalid ID without token", invalidWorkOrderContextPath, "Authorization", "", http.StatusUnauthorized},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			request := authorizedWorkOrderContextRequest(test.path)
			if test.value == "" {
				request.Header.Del(test.header)
			} else {
				request.Header.Set(test.header, test.value)
			}
			client := workOrderClientWithoutERPNext(t)
			requestWorkOrderContext(t, client, testWorkOrderContextAuth(t), request, test.wantStatus)
		})
	}
}

func TestWorkOrderContextRedactsERPNextFailure(t *testing.T) {
	const privateBody = "private details from the ERPNext response"
	for _, test := range []struct {
		name           string
		upstreamStatus int
		wantStatus     int
	}{
		{"unavailable upstream", http.StatusInternalServerError, http.StatusServiceUnavailable},
		{"malformed success response", http.StatusOK, http.StatusBadGateway},
	} {
		t.Run(test.name, func(t *testing.T) {
			var calls int
			client := newERPClient(sampleERPConfig(t))
			client.httpClient.Transport = testTransport(func(_ *http.Request) (*http.Response, error) {
				calls++
				return &http.Response{
					StatusCode: test.upstreamStatus,
					Header:     http.Header{"Content-Type": {"application/json"}},
					Body:       io.NopCloser(strings.NewReader(privateBody)),
				}, nil
			})
			request := authorizedWorkOrderContextRequest(workOrderContextPath)
			response := requestWorkOrderContext(t, client, testWorkOrderContextAuth(t), request, test.wantStatus)
			if calls != 1 {
				t.Errorf("ERPNext requests = %d, want 1", calls)
			}
			body, err := io.ReadAll(response.Body)
			if err != nil {
				t.Fatalf("read adapter error response: %v", err)
			}
			if strings.Contains(string(body), privateBody) {
				t.Error("adapter exposed the ERPNext response body")
			}
		})
	}
}

func TestWorkOrderContextHidesUnavailableOrders(t *testing.T) {
	tests := []struct {
		name           string
		upstreamStatus int
		upstreamBody   string
	}{
		{"plant outside request scope", http.StatusOK, `{"data":{"name":"WO-DEMO-001","company":"Second Factory","status":"private order status","actual_start_date":"2026-11-09","operations":[],"modified":"2026-11-09 08:00:00"}}`},
		{"unmapped company", http.StatusOK, `{"data":{"name":"WO-DEMO-001","company":"Unmapped Factory","status":"private order status","actual_start_date":"2026-11-09","operations":[],"modified":"2026-11-09 08:00:00"}}`},
		{"upstream forbidden", http.StatusForbidden, "private upstream error"},
		{"upstream not found", http.StatusNotFound, "private upstream error"},
	}
	for _, test := range tests {
		t.Run(test.name, func(t *testing.T) {
			var calls int
			client := newERPClient(sampleERPConfig(t))
			client.httpClient.Transport = testTransport(func(_ *http.Request) (*http.Response, error) {
				calls++
				return &http.Response{
					StatusCode: test.upstreamStatus,
					Header:     http.Header{"Content-Type": {"application/json"}},
					Body:       io.NopCloser(strings.NewReader(test.upstreamBody)),
				}, nil
			})

			// The configured allowlist includes SECOND-PLANT. This request only permits DEMO-PLANT.
			request := authorizedWorkOrderContextRequest(workOrderContextPath)
			response := requestWorkOrderContext(t, client, testWorkOrderContextAuth(t), request, http.StatusNotFound)
			if calls != 1 {
				t.Errorf("ERPNext requests = %d, want 1", calls)
			}
			body, err := io.ReadAll(response.Body)
			if err != nil {
				t.Fatalf("read adapter error response: %v", err)
			}
			for _, private := range []string{"Second Factory", "Unmapped Factory", "SECOND-PLANT", "private order status", "2026-11-09", "private upstream error"} {
				if strings.Contains(string(body), private) {
					t.Errorf("adapter exposed ERPNext information %q", private)
				}
			}
		})
	}
}

func testWorkOrderContextAuth(t *testing.T) *sourceAuth {
	t.Helper()
	return newSourceAuth(sampleERPConfig(t))
}

func authorizedWorkOrderContextRequest(path string) *http.Request {
	request := httptest.NewRequest(http.MethodGet, path, nil)
	request.Header.Set("Authorization", "Bearer "+sampleERPToken)
	request.Header.Set("X-MES-Tenant", sampleERPTenant)
	request.Header.Set("X-MES-Plants", "DEMO-PLANT")
	return request
}

func workOrderClientWithoutERPNext(t *testing.T) *ERPClient {
	t.Helper()
	client := newERPClient(sampleERPConfig(t))
	client.httpClient.Transport = testTransport(func(r *http.Request) (*http.Response, error) {
		t.Fatalf("unexpected ERPNext request: %s %s", r.Method, r.URL.EscapedPath())
		return nil, nil
	})
	return client
}

func requestWorkOrderContext(t *testing.T, client *ERPClient, auth *sourceAuth, request *http.Request, wantStatus int) *http.Response {
	t.Helper()
	recorder := httptest.NewRecorder()
	newRouter(client, auth).ServeHTTP(recorder, request)
	response := recorder.Result()
	t.Cleanup(func() { response.Body.Close() })
	if response.StatusCode != wantStatus {
		t.Fatalf("GET %s returned %d, want %d. Response: %s", request.URL.EscapedPath(), response.StatusCode, wantStatus, recorder.Body)
	}
	if got := response.Header.Get("Cache-Control"); got != "no-store" {
		t.Errorf("GET %s Cache-Control = %q, want no-store", request.URL.EscapedPath(), got)
	}
	return response
}
