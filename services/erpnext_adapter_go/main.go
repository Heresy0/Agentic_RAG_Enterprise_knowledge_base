package main

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"net/http"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"
)

const sourceContract = "erpnext-read-only-v1:execution-v1"

var errInvalidInput = errors.New("invalid request parameter")

func main() {
	config, err := loadConfig()
	if err != nil {
		log.Fatal(err)
	}
	addr := os.Getenv("ERP_ADAPTER_LISTEN_ADDR")
	if addr == "" {
		addr = "127.0.0.1:18091"
	}
	client := newERPClient(config)
	server := &http.Server{
		Addr:              addr,
		Handler:           newRouter(client, newSourceAuth(config)),
		ReadHeaderTimeout: 5 * time.Second,
		WriteTimeout:      7 * time.Second,
		IdleTimeout:       60 * time.Second,
		MaxHeaderBytes:    16 << 10,
	}
	log.Printf("ERPNext adapter listening on %s", server.Addr)
	log.Fatal(server.ListenAndServe())
}

func newRouter(client *ERPClient, auth *sourceAuth) *http.ServeMux {
	mux := http.NewServeMux()

	mux.HandleFunc("GET /health", func(w http.ResponseWriter, _ *http.Request) {
		writeJSON(w, http.StatusOK, map[string]string{
			"status": "ok",
			"mode":   "erpnext_read_only",
		})
	})

	// Each business route shares the same authorization and request deadline.
	protect := func(path string, handler func(*http.Request, map[string]struct{}) (any, error)) {
		mux.HandleFunc("GET "+path, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Cache-Control", "no-store")
			if client == nil || auth == nil {
				writeRouteError(w, errUpstreamUnavailable)
				return
			}
			plants, status := auth.authorize(r)
			if status == http.StatusUnauthorized {
				writeJSON(w, status, map[string]string{"detail": "源调用身份无效。"})
				return
			}
			if status != http.StatusOK {
				writeRouteError(w, errWorkOrderNotFound)
				return
			}
			ctx, cancel := context.WithTimeout(r.Context(), 4*time.Second)
			defer cancel()
			value, err := handler(r.WithContext(ctx), plants)
			if err != nil {
				writeRouteError(w, err)
				return
			}
			if ctx.Err() != nil {
				writeRouteError(w, errUpstreamUnavailable)
				return
			}
			writeJSON(w, http.StatusOK, value)
		})
	}

	protect("/v1/source", func(_ *http.Request, _ map[string]struct{}) (any, error) {
		return sourceDescriptor(client.config)
	})

	protect("/v1/work-orders", func(r *http.Request, plants map[string]struct{}) (any, error) {
		limit, cursor, binding, err := parsePageRequest(r, client.config, plants, "", "")
		if err != nil {
			return nil, err
		}
		items, last, err := client.ListWorkOrders(r.Context(), plants, cursor.Last, limit)
		if err != nil {
			return nil, err
		}
		next, err := encodeCursor(last, "", binding, client.config.ReadToken)
		if err != nil {
			return nil, err
		}
		return WorkOrderPage{Items: items, NextCursor: next}, nil
	})

	protect("/v1/work-orders/{work_order_id}/operations", func(r *http.Request, plants map[string]struct{}) (any, error) {
		id := r.PathValue("work_order_id")
		if !workOrderIDPattern.MatchString(id) {
			return nil, errInvalidInput
		}
		return client.ListOperations(r.Context(), id, plants)
	})

	protect("/v1/work-orders/{work_order_id}/operations/{operation_id}/job-cards", func(r *http.Request, plants map[string]struct{}) (any, error) {
		id := r.PathValue("work_order_id")
		operationID := r.PathValue("operation_id")
		if !workOrderIDPattern.MatchString(id) || !workOrderIDPattern.MatchString(operationID) {
			return nil, errInvalidInput
		}
		limit, cursor, binding, err := parsePageRequest(r, client.config, plants, id, operationID)
		if err != nil {
			return nil, err
		}
		items, last, revision, err := client.ListJobCards(r.Context(), id, operationID, plants, cursor.Last, limit, cursor.ParentRevision)
		if err != nil {
			return nil, err
		}
		next, err := encodeCursor(last, revision, binding, client.config.ReadToken)
		if err != nil {
			return nil, err
		}
		return JobCardPage{
			WorkOrderID:    id,
			OperationID:    operationID,
			SourceRevision: revision,
			Items:          items,
			NextCursor:     next,
		}, nil
	})

	protect("/v1/work-orders/{work_order_id}/context", func(r *http.Request, plants map[string]struct{}) (any, error) {
		id := r.PathValue("work_order_id")
		if !workOrderIDPattern.MatchString(id) {
			return nil, errInvalidInput
		}
		query, err := url.ParseQuery(r.URL.RawQuery)
		if err != nil {
			return nil, errInvalidInput
		}
		operationID, err := optionalID(query, "operation_id")
		if err != nil {
			return nil, err
		}
		jobCardID, err := optionalID(query, "job_card_id")
		if err != nil || jobCardID != "" && operationID == "" {
			return nil, errInvalidInput
		}
		return client.ReadWorkOrder(r.Context(), id, operationID, jobCardID, plants)
	})

	return mux
}

func optionalID(query url.Values, name string) (string, error) {
	values, present := query[name]
	if !present {
		return "", nil
	}
	if len(values) != 1 || !workOrderIDPattern.MatchString(values[0]) {
		return "", errInvalidInput
	}
	return values[0], nil
}

func parsePageRequest(r *http.Request, config adapterConfig, plants map[string]struct{}, id, operationID string) (int, cursorData, string, error) {
	query, err := url.ParseQuery(r.URL.RawQuery)
	if err != nil {
		return 0, cursorData{}, "", errInvalidInput
	}

	limit := 20
	if values, present := query["limit"]; present {
		if len(values) != 1 {
			return 0, cursorData{}, "", errInvalidInput
		}
		limit, err = strconv.Atoi(values[0])
		if err != nil || limit < 1 || limit > 20 {
			return 0, cursorData{}, "", errInvalidInput
		}
	}

	wire := ""
	if values, present := query["cursor"]; present {
		if len(values) != 1 || values[0] == "" {
			return 0, cursorData{}, "", errInvalidCursor
		}
		wire = values[0]
	}
	binding, err := cursorBinding(config, plants, limit, id, operationID)
	if err != nil {
		return 0, cursorData{}, "", err
	}
	cursor, err := decodeCursor(wire, binding, config.ReadToken, id != "")
	return limit, cursor, binding, err
}

func sourceDescriptor(config adapterConfig) (map[string]string, error) {
	digest, err := canonicalDigest(map[string]any{
		"endpoint":       strings.TrimRight(config.BaseURL, "/"),
		"company_plants": config.CompanyPlants,
		"timezone":       config.Timezone,
		"contract":       sourceContract,
	})
	if err != nil {
		return nil, err
	}
	return map[string]string{
		"schema_version":       "erpnext-live-source-v1",
		"source_kind":          "live",
		"tenant_id":            config.TenantID,
		"source_system_id":     config.SourceSystemID,
		"source_contract":      sourceContract,
		"configuration_sha256": digest,
	}, nil
}

func writeRouteError(w http.ResponseWriter, err error) {
	status, detail := http.StatusBadGateway, "业务来源返回的数据无法验证。"
	switch {
	case errors.Is(err, errWorkOrderNotFound):
		status, detail = http.StatusNotFound, "工单不存在或不可访问。"
	case errors.Is(err, errUpstreamUnavailable), errors.Is(err, context.DeadlineExceeded):
		status, detail = http.StatusServiceUnavailable, "业务来源暂不可用，请稍后重新查询。"
	case errors.Is(err, errContextChanged):
		status, detail = http.StatusConflict, "工单记录已变化，请重新查询。"
	case errors.Is(err, errInvalidCursor):
		status, detail = http.StatusUnprocessableEntity, "分页游标无效或业务范围已变化。"
	case errors.Is(err, errInvalidInput):
		status, detail = http.StatusUnprocessableEntity, "请求参数无效。"
	}
	writeJSON(w, status, map[string]string{"detail": detail})
}

func writeJSON(w http.ResponseWriter, status int, value any) {
	w.Header().Set("Content-Type", "application/json; charset=utf-8")
	w.WriteHeader(status)
	if err := json.NewEncoder(w).Encode(value); err != nil {
		log.Print("ERPNext adapter could not write JSON response")
	}
}
