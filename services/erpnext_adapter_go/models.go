package main

import "encoding/json"

type WorkOrder struct {
	SchemaVersion        string            `json:"schema_version"`
	SourceSystemID       string            `json:"source_system_id"`
	TenantID             string            `json:"tenant_id"`
	PlantCode            string            `json:"plant_code"`
	ID                   string            `json:"work_order_id"`
	SourceRecordID       string            `json:"source_record_id"`
	ProductModel         *string           `json:"product_model"`
	OperationCode        *string           `json:"operation_code"`
	RouteRevision        *string           `json:"route_revision"`
	BatchNo              *string           `json:"batch_no"`
	ActualStartedAt      *string           `json:"actual_started_at"`
	ActualStartPrecision *string           `json:"actual_start_precision"`
	ReportedAt           *string           `json:"reported_at"`
	Status               string            `json:"status"`
	ChangeNoticeRefs     []string          `json:"change_notice_refs"`
	SourceRevision       string            `json:"source_revision"`
	SourceUpdatedAt      string            `json:"source_updated_at"`
	Execution            *ExecutionContext `json:"execution,omitempty"`
}

type WorkOrderPage struct {
	Items      []WorkOrder `json:"items"`
	NextCursor *string     `json:"next_cursor"`
}

type OperationChoice struct {
	OperationID          string  `json:"operation_id"`
	OperationCode        string  `json:"operation_code"`
	Status               string  `json:"status"`
	ActualStartedAt      *string `json:"actual_started_at"`
	ActualStartPrecision *string `json:"actual_start_precision"`
}

type OperationPage struct {
	WorkOrderID    string            `json:"work_order_id"`
	SourceRevision string            `json:"source_revision"`
	Items          []OperationChoice `json:"items"`
}

type JobCardChoice struct {
	JobCardID            string  `json:"job_card_id"`
	WorkOrderID          string  `json:"work_order_id"`
	OperationID          string  `json:"operation_id"`
	OperationCode        string  `json:"operation_code"`
	Status               string  `json:"status"`
	SourceUpdatedAt      string  `json:"source_updated_at"`
	ActualStartedAt      *string `json:"actual_started_at"`
	ActualStartPrecision *string `json:"actual_start_precision"`
}

type JobCardPage struct {
	WorkOrderID    string          `json:"work_order_id"`
	OperationID    string          `json:"operation_id"`
	SourceRevision string          `json:"source_revision"`
	Items          []JobCardChoice `json:"items"`
	NextCursor     *string         `json:"next_cursor"`
}

type ExecutionContext struct {
	OperationID              string  `json:"operation_id"`
	OperationActualStartedAt *string `json:"operation_actual_started_at"`
	OperationStartPrecision  *string `json:"operation_start_precision"`
	OperationStatus          string  `json:"operation_status"`
	JobCardID                *string `json:"job_card_id"`
	JobCardActualStartedAt   *string `json:"job_card_actual_started_at"`
	JobCardStartPrecision    *string `json:"job_card_start_precision"`
	JobCardStatus            *string `json:"job_card_status"`
	JobCardUpdatedAt         *string `json:"job_card_updated_at"`
}

type rawWorkOrder struct {
	Name            string          `json:"name"`
	Company         string          `json:"company"`
	ProductionItem  *string         `json:"production_item"`
	Status          string          `json:"status"`
	Operations      []*rawOperation `json:"operations"`
	ActualStartDate *string         `json:"actual_start_date"`
	Modified        string          `json:"modified"`
}

type rawOperation struct {
	Name            string  `json:"name"`
	Operation       *string `json:"operation"`
	Status          string  `json:"status"`
	ActualStartTime *string `json:"actual_start_time"`
}

type rawJobCard struct {
	Name            string          `json:"name"`
	WorkOrder       string          `json:"work_order"`
	OperationID     string          `json:"operation_id"`
	Operation       string          `json:"operation"`
	Company         string          `json:"company"`
	ProductionItem  *string         `json:"production_item"`
	ActualStartDate *string         `json:"actual_start_date"`
	Status          string          `json:"status"`
	Modified        string          `json:"modified"`
	DocStatus       json.RawMessage `json:"docstatus"`
}
