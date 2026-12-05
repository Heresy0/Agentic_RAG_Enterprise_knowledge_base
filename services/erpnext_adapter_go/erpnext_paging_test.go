package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"reflect"
	"strings"
	"testing"
	"time"
)

const (
	pagingWorkOrders = "/v1/work-orders"
	pagingOrderID    = "wo-alpha"
	pagingOrderPath  = pagingWorkOrders + "/" + pagingOrderID
	pagingCardsPath  = pagingOrderPath + "/operations/ROW-01/job-cards"
)

func TestERPWorkOrderRoutePagesOnlyAuthorizedCompanies(t *testing.T) {
	var calls []string
	router, config := newPagingTestRouter(t, func(r *http.Request) *http.Response {
		calls = append(calls, r.URL.Path)
		switch r.URL.Path {
		case "/api/resource/Work Order":
			query := r.URL.Query()
			switch {
			case strings.Contains(query.Get("filters"), "Beta Company"):
				assertERPPageQuery(t, query, `["name"]`, `[["company","in",["Beta Company"]],["name",">",""]]`, "2")
				return pagingERPResponse(`[]`)
			case strings.Contains(query.Get("filters"), pagingOrderID):
				assertERPPageQuery(t, query, `["name"]`, `[["company","in",["Alphabet Company","Mirror Company"]],["name",">","wo-alpha"]]`, "2")
				return pagingERPResponse(`[{"name":"WO-ZETA"}]`)
			default:
				assertERPPageQuery(t, query, `["name"]`, `[["company","in",["Alphabet Company","Mirror Company"]],["name",">",""]]`, "2")
				return pagingERPResponse(`[{"name":"wo-alpha"},{"name":"WO-ZETA"}]`)
			}
		case "/api/resource/Work Order/wo-alpha":
			return pagingERPResponse(pagingRawOrder("wo-alpha", "2026-11-09 08:10:00"))
		case "/api/resource/Work Order/WO-ZETA":
			return pagingERPResponse(pagingRawOrder("WO-ZETA", "2026-11-09 08:10:00"))
		default:
			t.Fatalf("unexpected ERPNext path %q", r.URL.Path)
			return nil
		}
	})

	first := decodePagingResponse[WorkOrderPage](t, pagingRequest(t, router, config, pagingWorkOrders+"?limit=1", "PLANT-A", http.StatusOK))
	if len(first.Items) != 1 || first.Items[0].ID != "wo-alpha" || first.Items[0].PlantCode != "PLANT-A" || first.NextCursor == nil {
		t.Fatalf("unexpected first page: %+v", first)
	}
	if want := []string{"/api/resource/Work Order", "/api/resource/Work Order/wo-alpha"}; !reflect.DeepEqual(calls, want) {
		t.Fatalf("page should fetch only the returned order, calls = %v, want %v", calls, want)
	}

	cursor := url.QueryEscape(*first.NextCursor)
	for _, tc := range []struct{ name, query, plant string }{
		{"tampered signature", "?limit=1&cursor=" + cursor + "x", "PLANT-A"},
		{"different page size", "?limit=2&cursor=" + cursor, "PLANT-A"},
		{"different plant scope", "?limit=1&cursor=" + cursor, "PLANT-B"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			before := len(calls)
			pagingRequest(t, router, config, pagingWorkOrders+tc.query, tc.plant, http.StatusUnprocessableEntity)
			if len(calls) != before {
				t.Fatalf("invalid cursor reached ERPNext, calls = %v", calls[before:])
			}
		})
	}

	second := decodePagingResponse[WorkOrderPage](t, pagingRequest(t, router, config, pagingWorkOrders+"?limit=1&cursor="+cursor, "PLANT-A", http.StatusOK))
	if len(second.Items) != 1 || second.Items[0].ID != "WO-ZETA" || second.NextCursor != nil {
		t.Fatalf("unexpected second page: %+v", second)
	}
	empty := decodePagingResponse[WorkOrderPage](t, pagingRequest(t, router, config, pagingWorkOrders+"?limit=1", "PLANT-B", http.StatusOK))
	if empty.Items == nil || len(empty.Items) != 0 || empty.NextCursor != nil {
		t.Fatalf("empty page must serialize items as [] and no cursor: %+v", empty)
	}
}

func TestERPOperationSelectionRechecksJobCardParent(t *testing.T) {
	for _, tc := range []struct {
		name            string
		cardOperationID string
		changeParent    bool
		wantStatus      int
		wantParentReads int
	}{
		{"valid selection", "ROW-01", false, http.StatusOK, 2},
		{"card belongs to a different row", "ROW-02", false, http.StatusNotFound, 1},
		{"parent changed during read", "ROW-01", true, http.StatusConflict, 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			parentReads, cardReads := 0, 0
			router, config := newPagingTestRouter(t, func(r *http.Request) *http.Response {
				switch r.URL.Path {
				case "/api/resource/Work Order/wo-alpha":
					parentReads++
					started := "2026-11-09 08:10:00"
					if tc.changeParent && parentReads == 2 {
						started = "2026-11-09 08:15:00"
					}
					return pagingERPResponse(pagingRawOrder(pagingOrderID, started))
				case "/api/resource/Job Card/JC-01":
					cardReads++
					if parentReads != 1 {
						t.Fatalf("job card must be read after first parent read, reads = %d", parentReads)
					}
					return pagingERPResponse(pagingRawCard("JC-01", tc.cardOperationID))
				default:
					t.Fatalf("unexpected ERPNext path %q", r.URL.Path)
					return nil
				}
			})

			operations := decodePagingResponse[OperationPage](t, pagingRequest(t, router, config, pagingOrderPath+"/operations", "PLANT-A", http.StatusOK))
			if operations.WorkOrderID != pagingOrderID || len(operations.Items) != 2 ||
				operations.Items[0].OperationID != "ROW-01" || operations.Items[1].OperationID != "ROW-02" ||
				operations.Items[0].OperationCode != operations.Items[1].OperationCode {
				t.Fatalf("operation selection must preserve two distinct rows with the same code: %+v", operations)
			}
			parentReads = 0
			rec := pagingRequest(t, router, config, pagingOrderPath+"/context?operation_id=ROW-01&job_card_id=JC-01", "PLANT-A", tc.wantStatus)
			if parentReads != tc.wantParentReads || cardReads != 1 {
				t.Fatalf("parent and card reads = (%d, %d), want (%d, 1)", parentReads, cardReads, tc.wantParentReads)
			}
			if tc.wantStatus != http.StatusOK {
				if strings.Contains(rec.Body.String(), "JC-01") {
					t.Fatal("failed selection returned card details")
				}
				return
			}

			order := decodePagingResponse[WorkOrder](t, rec)
			execution := order.Execution
			if order.SchemaVersion != "work-order-execution-v1" || order.ActualStartedAt != nil || execution == nil {
				t.Fatalf("expected a selected card and an unknown work-order start: %+v", order)
			}
			if execution.OperationID != "ROW-01" || execution.JobCardID == nil || *execution.JobCardID != "JC-01" ||
				execution.OperationActualStartedAt == nil || *execution.OperationActualStartedAt != "2026-11-09T08:10:00+08:00" ||
				execution.JobCardActualStartedAt == nil || *execution.JobCardActualStartedAt != "2026-11-09T08:12:00+08:00" {
				t.Fatalf("unexpected selected operation and card fields: %+v", execution)
			}
		})
	}
}

func TestERPJobCardPageRejectsStaleParentRevision(t *testing.T) {
	parentReads, listReads := 0, 0
	started := "2026-11-09 08:10:00"
	router, config := newPagingTestRouter(t, func(r *http.Request) *http.Response {
		switch r.URL.Path {
		case "/api/resource/Work Order/wo-alpha":
			parentReads++
			return pagingERPResponse(pagingRawOrder(pagingOrderID, started))
		case "/api/resource/Job Card":
			listReads++
			query := r.URL.Query()
			const fields = `["name","work_order","operation_id","operation","company","production_item","actual_start_date","status","modified","docstatus"]`
			if listReads == 1 {
				assertERPPageQuery(t, query, fields, `[["work_order","=","wo-alpha"],["operation_id","=","ROW-01"],["docstatus","<",2],["name",">",""]]`, "2")
				return pagingERPResponse("[" + pagingRawCard("JC-01", "ROW-01") + "," + pagingRawCard("JC-02", "ROW-01") + "]")
			}
			assertERPPageQuery(t, query, fields, `[["work_order","=","wo-alpha"],["operation_id","=","ROW-01"],["docstatus","<",2],["name",">","JC-01"]]`, "2")
			return pagingERPResponse("[" + pagingRawCard("JC-02", "ROW-01") + "]")
		default:
			t.Fatalf("unexpected ERPNext path %q", r.URL.Path)
			return nil
		}
	})

	first := decodePagingResponse[JobCardPage](t, pagingRequest(t, router, config, pagingCardsPath+"?limit=1", "PLANT-A", http.StatusOK))
	if first.OperationID != "ROW-01" || len(first.Items) != 1 || first.Items[0].JobCardID != "JC-01" || first.NextCursor == nil || first.SourceRevision == "" {
		t.Fatalf("unexpected job card page: %+v", first)
	}
	query := "?limit=1&cursor=" + url.QueryEscape(*first.NextCursor)
	pagingRequest(t, router, config, pagingOrderPath+"/operations/ROW-02/job-cards"+query, "PLANT-A", http.StatusUnprocessableEntity)
	if parentReads != 1 || listReads != 1 {
		t.Fatalf("cursor for a different operation reached ERPNext, reads = (%d, %d)", parentReads, listReads)
	}

	second := decodePagingResponse[JobCardPage](t, pagingRequest(t, router, config, pagingCardsPath+query, "PLANT-A", http.StatusOK))
	if len(second.Items) != 1 || second.Items[0].JobCardID != "JC-02" || second.NextCursor != nil || second.SourceRevision != first.SourceRevision {
		t.Fatalf("unexpected second job card page: %+v", second)
	}

	started = "2026-11-09 08:14:00"
	pagingRequest(t, router, config, pagingCardsPath+query, "PLANT-A", http.StatusConflict)
	if parentReads != 3 || listReads != 2 {
		t.Fatalf("stale cursor must stop after parent refresh, reads = (%d, %d)", parentReads, listReads)
	}
}

func TestERPSourceDescriptorRequiresAuthorization(t *testing.T) {
	router, config := newPagingTestRouter(t, func(_ *http.Request) *http.Response {
		t.Fatal("source descriptor must be served from configuration")
		return nil
	})
	unauthorized := httptest.NewRecorder()
	router.ServeHTTP(unauthorized, httptest.NewRequest(http.MethodGet, "/v1/source", nil))
	if unauthorized.Code != http.StatusUnauthorized {
		t.Fatalf("unauthenticated descriptor status = %d", unauthorized.Code)
	}

	descriptor := decodePagingResponse[map[string]string](t, pagingRequest(t, router, config, "/v1/source", "PLANT-A", http.StatusOK))
	want := map[string]string{
		"schema_version":       "erpnext-live-source-v1",
		"source_kind":          "live",
		"tenant_id":            config.TenantID,
		"source_system_id":     config.SourceSystemID,
		"source_contract":      "erpnext-read-only-v1:execution-v1",
		"configuration_sha256": "3642387a7089e9a539826c6dcb9da8d8d7dfc16d07a4ab2a82faff0d7911a9d7",
	}
	if !reflect.DeepEqual(descriptor, want) {
		t.Fatalf("descriptor shape or configuration hash differs: %+v", descriptor)
	}
}

func newPagingTestRouter(t *testing.T, upstream func(*http.Request) *http.Response) (http.Handler, adapterConfig) {
	t.Helper()
	location, err := time.LoadLocation("Asia/Shanghai")
	if err != nil {
		t.Fatal(err)
	}
	config := adapterConfig{
		TenantID:       "11111111-1111-4111-8111-111111111111",
		SourceSystemID: "erp-paging-fixture",
		BaseURL:        "https://erpnext.example.invalid/",
		Timezone:       "Asia/Shanghai",
		Location:       location,
		CompanyPlants:  map[string]string{"Alphabet Company": "PLANT-A", "Mirror Company": "PLANT-A", "Beta Company": "PLANT-B"},
		APIKey:         "fixture-paging-api-key",
		APISecret:      "fixture-paging-api-secret",
		ReadToken:      "fixture-paging-read-token-at-least-32",
	}
	client := newERPClient(config)
	client.httpClient.Transport = testTransport(func(r *http.Request) (*http.Response, error) {
		if r.Method != http.MethodGet || r.URL.Host != "erpnext.example.invalid" ||
			r.Header.Get("Authorization") != "token "+config.APIKey+":"+config.APISecret ||
			r.Header.Get("Accept-Encoding") != "identity" {
			t.Fatal("unexpected upstream method, host or headers")
		}
		return upstream(r), nil
	})
	return newRouter(client, newSourceAuth(config)), config
}

func pagingRequest(t *testing.T, handler http.Handler, config adapterConfig, target, scope string, wantStatus int) *httptest.ResponseRecorder {
	t.Helper()
	req := httptest.NewRequest(http.MethodGet, target, nil)
	req.Header.Set("Authorization", "Bearer "+config.ReadToken)
	req.Header.Set("X-MES-Tenant", config.TenantID)
	req.Header.Set("X-MES-Plants", scope)
	rec := httptest.NewRecorder()
	handler.ServeHTTP(rec, req)
	if rec.Code != wantStatus || rec.Header().Get("Cache-Control") != "no-store" {
		t.Fatalf("GET %s: status %d, want %d with no-store. Body: %s", target, rec.Code, wantStatus, rec.Body)
	}
	return rec
}

func decodePagingResponse[T any](t *testing.T, rec *httptest.ResponseRecorder) T {
	t.Helper()
	var value T
	if err := json.Unmarshal(rec.Body.Bytes(), &value); err != nil {
		t.Fatal(err)
	}
	return value
}

func pagingERPResponse(data string) *http.Response {
	return &http.Response{
		StatusCode: http.StatusOK,
		Header:     http.Header{"Content-Type": {"application/json"}},
		Body:       io.NopCloser(strings.NewReader(`{"data":` + data + `}`)),
	}
}

func assertERPPageQuery(t *testing.T, query url.Values, fields, filters, limit string) {
	t.Helper()
	if query.Get("order_by") != "name asc" || query.Get("limit_page_length") != limit {
		t.Fatalf("unexpected upstream paging query: %v", query)
	}
	for key, want := range map[string]string{"fields": fields, "filters": filters} {
		var actualValue, wantValue any
		if err := json.Unmarshal([]byte(want), &wantValue); err != nil {
			t.Fatalf("invalid test query fixture for %s: %v", key, err)
		}
		if err := json.Unmarshal([]byte(query.Get(key)), &actualValue); err != nil || !reflect.DeepEqual(actualValue, wantValue) {
			t.Errorf("upstream %s = %s, want %s", key, query.Get(key), want)
		}
	}
}

func pagingRawOrder(name, operationStart string) string {
	return fmt.Sprintf(`{"name":%q,"company":"Alphabet Company","production_item":"P-1","status":"In Process","modified":"2026-11-09 08:00:00","operations":[{"name":"ROW-01","operation":"OP-10","status":"Work in Progress","actual_start_time":%q},{"name":"ROW-02","operation":"OP-10","status":"Pending"}]}`, name, operationStart)
}

func pagingRawCard(name, operationID string) string {
	return fmt.Sprintf(`{"name":%q,"work_order":"wo-alpha","operation_id":%q,"operation":"OP-10","company":"Alphabet Company","production_item":"P-1","status":"Work in Progress","docstatus":1,"actual_start_date":"2026-11-09 08:12:00","modified":"2026-11-09 08:13:00"}`, name, operationID)
}
