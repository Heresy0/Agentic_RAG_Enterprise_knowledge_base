package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"mime"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strconv"
	"strings"
	"time"
)

const (
	workOrderPath      = "/api/resource/Work%20Order"
	jobCardPath        = "/api/resource/Job%20Card"
	maxERPResponseSize = 256 * 1024
)

var (
	errWorkOrderNotFound   = errors.New("work order not found or inaccessible")
	errInvalidResponse     = errors.New("invalid ERPNext response")
	errUpstreamUnavailable = errors.New("ERPNext unavailable")
	errContextChanged      = errors.New("ERPNext source revision changed")
	workOrderIDPattern     = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$`)
)

type ERPClient struct {
	config     adapterConfig
	httpClient *http.Client
}

func newERPClient(config adapterConfig) *ERPClient {
	dialer := &net.Dialer{Timeout: 2 * time.Second, KeepAlive: 30 * time.Second}
	return &ERPClient{
		config: config,
		httpClient: &http.Client{
			Timeout: 3 * time.Second,
			Transport: &http.Transport{
				// 不使用系统代理。连接目标由启动配置固定。
				DialContext:            dialer.DialContext,
				TLSHandshakeTimeout:    3 * time.Second,
				ResponseHeaderTimeout:  3 * time.Second,
				MaxResponseHeaderBytes: 32 * 1024,
				MaxConnsPerHost:        10,
				IdleConnTimeout:        30 * time.Second,
				DisableCompression:     true,
			},
			CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
	}
}

// get 只读固定资源，把 ERPNext 响应的 data 部分解码到指定结构。
func (c *ERPClient) get(ctx context.Context, path string, params url.Values, output any) error {
	endpoint := strings.TrimRight(c.config.BaseURL, "/") + path
	req, err := http.NewRequestWithContext(ctx, http.MethodGet, endpoint, nil)
	if err != nil {
		return errInvalidResponse
	}
	req.URL.RawQuery = params.Encode()
	req.Header.Set("Accept", "application/json")
	req.Header.Set("Accept-Encoding", "identity")
	req.Header.Set("Authorization", "token "+c.config.APIKey+":"+c.config.APISecret)

	response, err := c.httpClient.Do(req)
	if err != nil {
		return errUpstreamUnavailable
	}
	defer response.Body.Close()

	status := response.StatusCode
	switch {
	case status == http.StatusForbidden || status == http.StatusNotFound:
		return errWorkOrderNotFound
	case status == http.StatusUnauthorized || status == http.StatusTooManyRequests || status >= 500:
		return errUpstreamUnavailable
	case status != http.StatusOK:
		return errInvalidResponse
	}

	mediaType, _, err := mime.ParseMediaType(response.Header.Get("Content-Type"))
	if err != nil || mediaType != "application/json" {
		return errInvalidResponse
	}
	encoding := response.Header.Get("Content-Encoding")
	if encoding != "" && !strings.EqualFold(encoding, "identity") {
		return errInvalidResponse
	}
	if response.ContentLength > maxERPResponseSize {
		return errInvalidResponse
	}

	body, err := io.ReadAll(io.LimitReader(response.Body, maxERPResponseSize+1))
	if err != nil {
		if errors.Is(err, io.ErrUnexpectedEOF) {
			return errInvalidResponse
		}
		return errUpstreamUnavailable
	}
	if len(body) > maxERPResponseSize {
		return errInvalidResponse
	}

	var envelope struct {
		Data json.RawMessage `json:"data"`
	}
	if err := json.Unmarshal(body, &envelope); err != nil ||
		len(envelope.Data) == 0 || string(envelope.Data) == "null" {
		return errInvalidResponse
	}
	if err := json.Unmarshal(envelope.Data, output); err != nil {
		return errInvalidResponse
	}
	return nil
}

func (c *ERPClient) readWorkOrder(ctx context.Context, id string, plants map[string]struct{}) (rawWorkOrder, WorkOrder, error) {
	if !workOrderIDPattern.MatchString(id) {
		return rawWorkOrder{}, WorkOrder{}, errInvalidResponse
	}

	var raw rawWorkOrder
	path := workOrderPath + "/" + escapeERPIdentifier(id)
	if err := c.get(ctx, path, nil, &raw); err != nil {
		return rawWorkOrder{}, WorkOrder{}, err
	}
	record, err := projectWorkOrder(raw, c.config, plants)
	if err != nil {
		return rawWorkOrder{}, WorkOrder{}, err
	}
	if record.ID != id {
		return rawWorkOrder{}, WorkOrder{}, errInvalidResponse
	}
	if err := c.rejectCredentials(record); err != nil {
		return rawWorkOrder{}, WorkOrder{}, err
	}
	return raw, record, nil
}

func (c *ERPClient) ReadWorkOrder(ctx context.Context, id, operationID, jobCardID string, plants map[string]struct{}) (WorkOrder, error) {
	if (operationID != "" && !workOrderIDPattern.MatchString(operationID)) ||
		(jobCardID != "" && (operationID == "" || !workOrderIDPattern.MatchString(jobCardID))) {
		return WorkOrder{}, errInvalidResponse
	}

	raw, base, err := c.readWorkOrder(ctx, id, plants)
	if err != nil {
		return WorkOrder{}, err
	}
	if operationID == "" {
		return base, nil
	}
	operation, err := selectedOperation(raw, operationID, c.config.Location)
	if err != nil {
		return WorkOrder{}, err
	}

	var card *JobCardChoice
	if jobCardID != "" {
		value, err := c.readJobCard(ctx, jobCardID, raw, operation)
		if err != nil {
			return WorkOrder{}, err
		}
		// 卡片来自单独的请求，交付前重新读取一次父级工单和工序。
		if err := c.verifyParent(ctx, base, operation, plants); err != nil {
			return WorkOrder{}, err
		}
		card = &value
	}

	record, err := executionRecord(base, operation, card)
	if err != nil {
		return WorkOrder{}, err
	}
	if err := c.rejectCredentials(record); err != nil {
		return WorkOrder{}, err
	}
	return record, nil
}

func (c *ERPClient) readJobCard(ctx context.Context, id string, workOrder rawWorkOrder, operation OperationChoice) (JobCardChoice, error) {
	var raw rawJobCard
	if err := c.get(ctx, jobCardPath+"/"+escapeERPIdentifier(id), nil, &raw); err != nil {
		return JobCardChoice{}, err
	}
	card, err := jobCardChoice(raw, workOrder, operation, c.config.Location)
	if err != nil {
		return JobCardChoice{}, err
	}
	if card.JobCardID != id {
		return JobCardChoice{}, errInvalidResponse
	}
	if err := c.rejectCredentials(card); err != nil {
		return JobCardChoice{}, err
	}
	return card, nil
}

func (c *ERPClient) verifyParent(ctx context.Context, base WorkOrder, operation OperationChoice, plants map[string]struct{}) error {
	before, err := executionRecord(base, operation, nil)
	if err != nil {
		return err
	}
	fresh, current, err := c.readWorkOrder(ctx, base.ID, plants)
	if err != nil {
		return err
	}
	currentOperation, err := selectedOperation(fresh, operation.OperationID, c.config.Location)
	if err != nil {
		return err
	}
	after, err := executionRecord(current, currentOperation, nil)
	if err != nil {
		return err
	}
	beforeDigest, err := canonicalDigest(before)
	if err != nil {
		return errInvalidResponse
	}
	afterDigest, err := canonicalDigest(after)
	if err != nil {
		return errInvalidResponse
	}
	if beforeDigest != afterDigest {
		return errContextChanged
	}
	return nil
}

func (c *ERPClient) ListOperations(ctx context.Context, id string, plants map[string]struct{}) (OperationPage, error) {
	raw, order, err := c.readWorkOrder(ctx, id, plants)
	if err != nil {
		return OperationPage{}, err
	}
	items, err := operationChoices(raw, c.config.Location)
	if err != nil {
		return OperationPage{}, err
	}
	page := OperationPage{WorkOrderID: id, SourceRevision: order.SourceRevision, Items: items}
	if err := c.rejectCredentials(page); err != nil {
		return OperationPage{}, err
	}
	return page, nil
}

func (c *ERPClient) ListWorkOrders(ctx context.Context, plants map[string]struct{}, after string, limit int) ([]WorkOrder, string, error) {
	if !validPageInput(after, limit) {
		return nil, "", errInvalidResponse
	}
	companies := make([]string, 0, len(c.config.CompanyPlants))
	for company, plant := range c.config.CompanyPlants {
		if _, allowed := plants[plant]; allowed {
			companies = append(companies, company)
		}
	}
	if len(companies) == 0 {
		return nil, "", errWorkOrderNotFound
	}
	slices.Sort(companies)
	params, err := listQuery([]string{"name"}, [][]any{
		{"company", "in", companies},
		{"name", ">", after},
	}, limit)
	if err != nil {
		return nil, "", err
	}
	var rows []struct {
		Name string `json:"name"`
	}
	if err := c.get(ctx, workOrderPath, params, &rows); err != nil {
		return nil, "", err
	}
	if len(rows) > limit+1 {
		return nil, "", errInvalidResponse
	}
	// 直接沿用 ERPNext 的数据库排序，避免 Go 的大小写排序规则改变分页。
	seen := make(map[string]struct{}, len(rows))
	for _, row := range rows {
		if !validPageID(row.Name, after, seen) {
			return nil, "", errInvalidResponse
		}
		seen[row.Name] = struct{}{}
	}

	records := make([]WorkOrder, 0, min(limit, len(rows)))
	for _, row := range rows[:min(limit, len(rows))] {
		_, order, err := c.readWorkOrder(ctx, row.Name, plants)
		if err != nil {
			return nil, "", err
		}
		records = append(records, order)
	}
	next := ""
	if len(rows) > limit {
		next = rows[limit-1].Name
	}
	return records, next, nil
}

func (c *ERPClient) ListJobCards(ctx context.Context, id, operationID string, plants map[string]struct{}, after string, limit int, parentRevision string) ([]JobCardChoice, string, string, error) {
	if !validPageInput(after, limit) || !workOrderIDPattern.MatchString(operationID) {
		return nil, "", "", errInvalidResponse
	}
	raw, base, err := c.readWorkOrder(ctx, id, plants)
	if err != nil {
		return nil, "", "", err
	}
	operation, err := selectedOperation(raw, operationID, c.config.Location)
	if err != nil {
		return nil, "", "", err
	}
	parent, err := executionRecord(base, operation, nil)
	if err != nil {
		return nil, "", "", err
	}
	if parentRevision != "" && parentRevision != parent.SourceRevision {
		return nil, "", "", errContextChanged
	}

	fields := []string{"name", "work_order", "operation_id", "operation", "company", "production_item", "actual_start_date", "status", "modified", "docstatus"}
	params, err := listQuery(fields, [][]any{
		{"work_order", "=", id},
		{"operation_id", "=", operationID},
		{"docstatus", "<", 2},
		{"name", ">", after},
	}, limit)
	if err != nil {
		return nil, "", "", err
	}
	var rows []*rawJobCard
	if err := c.get(ctx, jobCardPath, params, &rows); err != nil {
		return nil, "", "", err
	}
	if len(rows) > limit+1 {
		return nil, "", "", errInvalidResponse
	}

	cards := make([]JobCardChoice, 0, len(rows))
	seen := make(map[string]struct{}, len(rows))
	for _, row := range rows {
		if row == nil {
			return nil, "", "", errInvalidResponse
		}
		card, err := jobCardChoice(*row, raw, operation, c.config.Location)
		if err != nil {
			return nil, "", "", err
		}
		if !validPageID(card.JobCardID, after, seen) {
			return nil, "", "", errInvalidResponse
		}
		if err := c.rejectCredentials(card); err != nil {
			return nil, "", "", err
		}
		seen[card.JobCardID] = struct{}{}
		cards = append(cards, card)
	}
	next := ""
	if len(cards) > limit {
		next = cards[limit-1].JobCardID
		cards = cards[:limit]
	}
	return cards, next, parent.SourceRevision, nil
}

func escapeERPIdentifier(id string) string {
	// Python quote(..., safe="") 也会转义编号中允许出现的冒号。
	return strings.ReplaceAll(url.PathEscape(id), ":", "%3A")
}

func validPageInput(after string, limit int) bool {
	return limit >= 1 && limit <= 20 && (after == "" || workOrderIDPattern.MatchString(after))
}

func validPageID(id, after string, seen map[string]struct{}) bool {
	_, duplicate := seen[id]
	return id != after && !duplicate && workOrderIDPattern.MatchString(id)
}

func listQuery(fields []string, filters [][]any, limit int) (url.Values, error) {
	encodedFields, err := json.Marshal(fields)
	if err != nil {
		return nil, errInvalidResponse
	}
	encodedFilters, err := json.Marshal(filters)
	if err != nil {
		return nil, errInvalidResponse
	}
	return url.Values{
		"fields":            {string(encodedFields)},
		"filters":           {string(encodedFilters)},
		"order_by":          {"name asc"},
		"limit_page_length": {strconv.Itoa(limit + 1)},
	}, nil
}

// 检查解码后的字符串值，避免 JSON 转义掩盖文本中的服务凭据。
func (c *ERPClient) rejectCredentials(value any) error {
	encoded, err := json.Marshal(value)
	if err != nil {
		return errInvalidResponse
	}
	var decoded any
	if err := json.Unmarshal(encoded, &decoded); err != nil {
		return errInvalidResponse
	}
	secrets := []string{c.config.APIKey, c.config.APISecret, c.config.ReadToken}
	if containsERPSecret(decoded, secrets) {
		return errInvalidResponse
	}
	return nil
}

func containsERPSecret(value any, secrets []string) bool {
	switch value := value.(type) {
	case string:
		for _, secret := range secrets {
			if secret != "" && strings.Contains(value, secret) {
				return true
			}
		}
	case []any:
		for _, item := range value {
			if containsERPSecret(item, secrets) {
				return true
			}
		}
	case map[string]any:
		for _, item := range value {
			if containsERPSecret(item, secrets) {
				return true
			}
		}
	}
	return false
}
