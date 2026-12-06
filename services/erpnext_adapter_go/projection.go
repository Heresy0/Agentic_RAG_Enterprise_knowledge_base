package main

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"time"
	"unicode/utf8"
)

func projectWorkOrder(raw rawWorkOrder, config adapterConfig, plants map[string]struct{}) (WorkOrder, error) {
	plant, configured := config.CompanyPlants[raw.Company]
	if _, allowed := plants[plant]; !configured || !allowed {
		return WorkOrder{}, errWorkOrderNotFound
	}
	if !workOrderIDPattern.MatchString(raw.Name) || !validSourceText(raw.Status) || raw.Operations == nil {
		return WorkOrder{}, errInvalidResponse
	}
	product := nonemptyString(raw.ProductionItem)
	if product != nil && !validSourceText(*product) {
		return WorkOrder{}, errInvalidResponse
	}

	// The work-order revision includes the ordered operation codes even when no
	// operation was selected. It does not use planned dates or report dates.
	operationFacts := make([]map[string]any, 0, len(raw.Operations))
	for _, row := range raw.Operations {
		if row == nil {
			return WorkOrder{}, errInvalidResponse
		}
		operationFacts = append(operationFacts, map[string]any{"operation": row.Operation})
	}
	var operationCode *string
	if len(raw.Operations) == 1 {
		operationCode = nonemptyString(raw.Operations[0].Operation)
		if operationCode != nil && !validSourceText(*operationCode) {
			return WorkOrder{}, errInvalidResponse
		}
	}

	started, precision, err := projectActualStart(raw.ActualStartDate, config.Location)
	if err != nil {
		return WorkOrder{}, err
	}
	modified, _, err := parseERPTimestamp(raw.Modified, config.Location, false)
	if err != nil {
		return WorkOrder{}, err
	}
	revision, err := canonicalDigest(map[string]any{
		"name":              raw.Name,
		"company":           raw.Company,
		"production_item":   raw.ProductionItem,
		"operations":        operationFacts,
		"actual_started_at": started,
		"status":            raw.Status,
		"modified":          formatERPTime(modified, false),
		"site_timezone":     config.Timezone,
		"plant":             plant,
	})
	if err != nil {
		return WorkOrder{}, errInvalidResponse
	}
	return WorkOrder{
		SchemaVersion:        "work-order-v1",
		SourceSystemID:       config.SourceSystemID,
		TenantID:             config.TenantID,
		PlantCode:            plant,
		ID:                   raw.Name,
		SourceRecordID:       raw.Name,
		ProductModel:         product,
		OperationCode:        operationCode,
		ActualStartedAt:      started,
		ActualStartPrecision: precision,
		Status:               raw.Status,
		ChangeNoticeRefs:     []string{},
		SourceRevision:       "erp-" + revision[:60],
		SourceUpdatedAt:      formatERPTime(modified, true),
	}, nil
}

func projectOperation(raw *rawOperation, loc *time.Location) (OperationChoice, error) {
	if raw == nil || !workOrderIDPattern.MatchString(raw.Name) ||
		raw.Operation == nil || !validSourceText(*raw.Operation) || !validSourceText(raw.Status) {
		return OperationChoice{}, errInvalidResponse
	}
	started, precision, err := projectActualStart(raw.ActualStartTime, loc)
	if err != nil {
		return OperationChoice{}, err
	}
	return OperationChoice{
		OperationID:          raw.Name,
		OperationCode:        *raw.Operation,
		Status:               raw.Status,
		ActualStartedAt:      started,
		ActualStartPrecision: precision,
	}, nil
}

func operationChoices(raw rawWorkOrder, loc *time.Location) ([]OperationChoice, error) {
	if raw.Operations == nil || len(raw.Operations) > 100 {
		return nil, errInvalidResponse
	}
	choices := make([]OperationChoice, 0, len(raw.Operations))
	seen := make(map[string]struct{}, len(raw.Operations))
	for _, row := range raw.Operations {
		choice, err := projectOperation(row, loc)
		if err != nil {
			return nil, err
		}
		if _, duplicate := seen[choice.OperationID]; duplicate {
			return nil, errInvalidResponse
		}
		seen[choice.OperationID] = struct{}{}
		choices = append(choices, choice)
	}
	return choices, nil
}

func selectedOperation(raw rawWorkOrder, id string, loc *time.Location) (OperationChoice, error) {
	var selected OperationChoice
	matches := 0
	for _, row := range raw.Operations {
		choice, err := projectOperation(row, loc)
		if err != nil {
			return OperationChoice{}, err
		}
		if choice.OperationID == id {
			selected = choice
			matches++
		}
	}
	if matches != 1 {
		return OperationChoice{}, errWorkOrderNotFound
	}
	return selected, nil
}

func jobCardChoice(raw rawJobCard, order rawWorkOrder, op OperationChoice, loc *time.Location) (JobCardChoice, error) {
	if raw.WorkOrder != order.Name || raw.OperationID != op.OperationID ||
		raw.Operation != op.OperationCode || raw.Company != order.Company ||
		!sameOptionalString(raw.ProductionItem, order.ProductionItem) {
		return JobCardChoice{}, errWorkOrderNotFound
	}
	docStatus := string(raw.DocStatus)
	if (docStatus != "0" && docStatus != "1") || raw.Status == "Cancelled" {
		return JobCardChoice{}, errWorkOrderNotFound
	}
	if !workOrderIDPattern.MatchString(raw.Name) || !validSourceText(raw.Status) {
		return JobCardChoice{}, errInvalidResponse
	}
	started, precision, err := projectActualStart(raw.ActualStartDate, loc)
	if err != nil {
		return JobCardChoice{}, err
	}
	modified, _, err := parseERPTimestamp(raw.Modified, loc, false)
	if err != nil {
		return JobCardChoice{}, err
	}
	return JobCardChoice{
		JobCardID:            raw.Name,
		WorkOrderID:          raw.WorkOrder,
		OperationID:          raw.OperationID,
		OperationCode:        raw.Operation,
		Status:               raw.Status,
		SourceUpdatedAt:      formatERPTime(modified, true),
		ActualStartedAt:      started,
		ActualStartPrecision: precision,
	}, nil
}

func executionRecord(base WorkOrder, op OperationChoice, card *JobCardChoice) (WorkOrder, error) {
	execution := ExecutionContext{
		OperationID:              op.OperationID,
		OperationActualStartedAt: op.ActualStartedAt,
		OperationStartPrecision:  op.ActualStartPrecision,
		OperationStatus:          op.Status,
	}
	if card != nil {
		execution.JobCardID = &card.JobCardID
		execution.JobCardActualStartedAt = card.ActualStartedAt
		execution.JobCardStartPrecision = card.ActualStartPrecision
		execution.JobCardStatus = &card.Status
		execution.JobCardUpdatedAt = &card.SourceUpdatedAt
		workOrderUpdated, err := time.Parse(time.RFC3339Nano, base.SourceUpdatedAt)
		if err != nil {
			return WorkOrder{}, errInvalidResponse
		}
		jobCardUpdated, err := time.Parse(time.RFC3339Nano, card.SourceUpdatedAt)
		if err != nil {
			return WorkOrder{}, errInvalidResponse
		}
		if jobCardUpdated.After(workOrderUpdated) {
			base.SourceUpdatedAt = card.SourceUpdatedAt
		}
	}
	revision, err := canonicalDigest(map[string]any{
		"work_order_revision": base.SourceRevision,
		"operation":           op,
		"job_card":            card,
	})
	if err != nil {
		return WorkOrder{}, errInvalidResponse
	}
	base.SchemaVersion = "work-order-execution-v1"
	base.OperationCode = &op.OperationCode
	base.Execution = &execution
	base.SourceRevision = "erp-" + revision[:60]
	return base, nil
}

func validSourceText(value string) bool {
	return value != "" && utf8.ValidString(value) && utf8.RuneCountInString(value) <= 80
}

func nonemptyString(value *string) *string {
	if value != nil && *value == "" {
		return nil
	}
	return value
}

func sameOptionalString(left, right *string) bool {
	if left == nil || right == nil {
		return left == right
	}
	return *left == *right
}

func projectActualStart(value *string, loc *time.Location) (*string, *string, error) {
	if value == nil || *value == "" {
		return nil, nil, nil
	}
	parsed, dateOnly, err := parseERPTimestamp(*value, loc, true)
	if err != nil {
		return nil, nil, err
	}
	started, precision := formatERPTime(parsed, false), "datetime"
	if dateOnly {
		started, precision = parsed.Format(time.DateOnly), "date"
	}
	return &started, &precision, nil
}

func parseERPTimestamp(value string, loc *time.Location, allowDate bool) (time.Time, bool, error) {
	if allowDate && len(value) == len(time.DateOnly) {
		parsed, err := time.Parse(time.DateOnly, value)
		if err == nil && parsed.Year() >= 1 {
			return parsed, true, nil
		}
		return time.Time{}, false, errInvalidResponse
	}
	if len(value) < 16 || value[10] != 'T' && value[10] != ' ' {
		return time.Time{}, false, errInvalidResponse
	}
	value = value[:10] + "T" + value[11:]
	for _, clock := range []string{"2006-01-02T15:04:05", "2006-01-02T15:04"} {
		for _, zone := range []string{"Z07:00", "-0700", "-07"} {
			parsed, err := time.Parse(clock+zone, value)
			if err == nil && validSourceTime(parsed) {
				return parsed.Truncate(time.Microsecond), false, nil
			}
		}
		if loc != nil {
			parsed, err := time.ParseInLocation(clock, value, loc)
			if err == nil && validSourceTime(parsed) {
				return parsed.Truncate(time.Microsecond), false, nil
			}
		}
	}
	return time.Time{}, false, errInvalidResponse
}

func validSourceTime(value time.Time) bool {
	_, offset := value.Zone()
	return value.Year() >= 1 && offset > -86400 && offset < 86400 && offset%60 == 0
}

func formatERPTime(value time.Time, utcZ bool) string {
	layout := "2006-01-02T15:04:05"
	if value.Nanosecond() != 0 {
		layout += ".000000"
	}
	if utcZ {
		return value.Format(layout + "Z07:00")
	}
	return value.Format(layout + "-07:00")
}

// Python hashes compact JSON with sorted keys and raw Unicode. Round-tripping
// through maps also sorts keys for Go structs nested inside a hash input.
func canonicalDigest(value any) (string, error) {
	encoded, err := json.Marshal(value)
	if err != nil {
		return "", err
	}
	decoder := json.NewDecoder(bytes.NewReader(encoded))
	decoder.UseNumber()
	var tree any
	if err := decoder.Decode(&tree); err != nil {
		return "", err
	}
	var buffer bytes.Buffer
	encoder := json.NewEncoder(&buffer)
	encoder.SetEscapeHTML(false)
	if err := encoder.Encode(tree); err != nil {
		return "", err
	}
	data := bytes.TrimSuffix(buffer.Bytes(), []byte{'\n'})
	var canonical bytes.Buffer
	for i := 0; i < len(data); i++ {
		if data[i] != '\\' || i+1 == len(data) {
			canonical.WriteByte(data[i])
			continue
		}
		// encoding/json escapes these two separators even with EscapeHTML off.
		// Consume ordinary escape pairs to keep literal '\u2028' text intact.
		switch {
		case bytes.HasPrefix(data[i:], []byte("\\u2028")):
			canonical.WriteRune('\u2028')
			i += 5
		case bytes.HasPrefix(data[i:], []byte("\\u2029")):
			canonical.WriteRune('\u2029')
			i += 5
		default:
			canonical.WriteByte(data[i])
			i++
			canonical.WriteByte(data[i])
		}
	}
	digest := sha256.Sum256(canonical.Bytes())
	return hex.EncodeToString(digest[:]), nil
}
