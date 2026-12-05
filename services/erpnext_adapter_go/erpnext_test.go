package main

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"
)

const (
	sampleERPTenant        = "11111111-1111-4111-8111-111111111111"
	sampleERPToken         = "erpnext-adapter-test-source-token-00000001"
	sampleERPWorkOrderBody = `{"data":{
		"name":"WO-DEMO-001",
		"company":"Demo Factory",
		"production_item":"DEMO-MODEL",
		"status":"Not Started",
		"actual_start_date":null,
		"planned_start_date":"2026-12-03",
		"operations":[],
		"modified":"2026-12-03 08:00:00"
	}}`
	sampleERPWorkOrderRevision = "erp-94adf0c045c9e373c0861f28b14d73d10987db915eeea8f1f996531fb72e"
)

type testTransport func(*http.Request) (*http.Response, error)

func (f testTransport) RoundTrip(r *http.Request) (*http.Response, error) {
	return f(r)
}

func sampleERPConfig(t *testing.T) adapterConfig {
	t.Helper()
	location, err := time.LoadLocation("Asia/Shanghai")
	if err != nil {
		t.Fatal(err)
	}
	return adapterConfig{
		TenantID:       sampleERPTenant,
		SourceSystemID: "erpnext-test",
		BaseURL:        "https://erpnext.test",
		Timezone:       "Asia/Shanghai",
		APIKey:         "erp-api-test-key",
		APISecret:      "erp-api-test-secret",
		ReadToken:      sampleERPToken,
		CompanyPlants: map[string]string{
			"Demo Factory":   "DEMO-PLANT",
			"Second Factory": "SECOND-PLANT",
		},
		Location: location,
	}
}

func TestReadWorkOrder(t *testing.T) {
	client := newERPClient(sampleERPConfig(t))

	client.httpClient.Transport = testTransport(func(r *http.Request) (*http.Response, error) {
		if r.Method != http.MethodGet ||
			r.URL.EscapedPath() != "/api/resource/Work%20Order/WO-DEMO-001" ||
			r.Header.Get("Authorization") != "token erp-api-test-key:erp-api-test-secret" {
			t.Fatalf("unexpected ERPNext request: %s %s", r.Method, r.URL)
		}
		return &http.Response{
			StatusCode: http.StatusOK,
			Header:     http.Header{"Content-Type": {"application/json"}},
			Body:       io.NopCloser(strings.NewReader(sampleERPWorkOrderBody)),
		}, nil
	})

	order, err := client.ReadWorkOrder(context.Background(), "WO-DEMO-001", "", "", map[string]struct{}{"DEMO-PLANT": {}})
	if err != nil {
		t.Fatal(err)
	}
	if order.ID != "WO-DEMO-001" || order.PlantCode != "DEMO-PLANT" ||
		order.Status != "Not Started" || order.ActualStartedAt != nil || order.ActualStartPrecision != nil {
		t.Fatalf("unexpected work order: %+v", order)
	}
	if order.SourceRevision != sampleERPWorkOrderRevision || order.SourceUpdatedAt != "2026-12-03T08:00:00+08:00" {
		t.Errorf("unexpected source revision or update time: %q, %q", order.SourceRevision, order.SourceUpdatedAt)
	}
}
