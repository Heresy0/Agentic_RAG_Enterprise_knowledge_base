package main

import (
	"encoding/json"
	"reflect"
	"testing"
	"time"
)

// Expected records were generated from the Python adapter's project_work_order,
// operation_choices, job_card_choice, and execution_record with these synthetic inputs.
// The Go tests do not require Python, ERPNext, or any deployed credentials.
func TestPythonAdapterProjectionCompatibility(t *testing.T) {
	config := pythonCompatibilityConfig(t)
	plants := map[string]struct{}{"PLANT-COMPAT": {}}

	var rawOrder rawWorkOrder
	if err := json.Unmarshal([]byte(`{
  "name": "WO-COMPAT",
  "company": "工厂<&\u2028",
  "production_item": "产品<&\u2029",
  "status": "In Process",
  "operations": [
    {
      "name": "ROW-01",
      "operation": "装配\u2028A<&",
      "status": "Completed",
      "actual_start_time": "2026-12-03T09:10:24.040Z"
    },
    {
      "name": "ROW-02",
      "operation": "装配\u2028A<&",
      "status": "Pending",
      "actual_start_time": null
    }
  ],
  "actual_start_date": "2026-12-02",
  "modified": "2026-12-03 10:11:12.3"
}`), &rawOrder); err != nil {
		t.Fatal(err)
	}
	order, err := projectWorkOrder(rawOrder, config, plants)
	if err != nil {
		t.Fatal(err)
	}
	assertPythonJSON(t, "work order", order, `{
  "schema_version": "work-order-v1",
  "source_system_id": "ERP-COMPAT",
  "tenant_id": "12345678-1234-1234-1234-123456789abc",
  "plant_code": "PLANT-COMPAT",
  "work_order_id": "WO-COMPAT",
  "source_record_id": "WO-COMPAT",
  "product_model": "产品<&\u2029",
  "operation_code": null,
  "route_revision": null,
  "batch_no": null,
  "actual_started_at": "2026-12-02",
  "actual_start_precision": "date",
  "reported_at": null,
  "status": "In Process",
  "change_notice_refs": [],
  "source_revision": "erp-69530b9f451fe259ed9fc9c277e6cabd24d66bfac4487b8bbbb63ed84298",
  "source_updated_at": "2026-12-03T10:11:12.300000+08:00"
}`)

	operations, err := operationChoices(rawOrder, config.Location)
	if err != nil {
		t.Fatal(err)
	}
	assertPythonJSON(t, "operation choices", operations, `[
  {
    "actual_started_at": "2026-12-03T09:10:24.040000+00:00",
    "actual_start_precision": "datetime",
    "operation_id": "ROW-01",
    "operation_code": "装配\u2028A<&",
    "status": "Completed"
  },
  {
    "actual_started_at": null,
    "actual_start_precision": null,
    "operation_id": "ROW-02",
    "operation_code": "装配\u2028A<&",
    "status": "Pending"
  }
]`)

	operation, err := selectedOperation(rawOrder, "ROW-01", config.Location)
	if err != nil {
		t.Fatal(err)
	}
	operationContext, err := executionRecord(order, operation, nil)
	if err != nil {
		t.Fatal(err)
	}
	if operationContext.SourceRevision != "erp-6d638b598b866543e5b09774156243fa20d02044e41fa770369047a5bb2c" {
		t.Fatalf("operation-only revision = %q", operationContext.SourceRevision)
	}

	var rawCard rawJobCard
	if err := json.Unmarshal([]byte(`{
  "name": "JC-COMPAT",
  "work_order": "WO-COMPAT",
  "operation_id": "ROW-01",
  "operation": "装配\u2028A<&",
  "company": "工厂<&\u2028",
  "production_item": "产品<&\u2029",
  "actual_start_date": null,
  "status": "Open",
  "modified": "2026-12-04T01:00:00.010Z",
  "docstatus": 1
}`), &rawCard); err != nil {
		t.Fatal(err)
	}
	card, err := jobCardChoice(rawCard, rawOrder, operation, config.Location)
	if err != nil {
		t.Fatal(err)
	}
	assertPythonJSON(t, "job card", card, `{
  "actual_started_at": null,
  "actual_start_precision": null,
  "job_card_id": "JC-COMPAT",
  "work_order_id": "WO-COMPAT",
  "operation_id": "ROW-01",
  "operation_code": "装配\u2028A<&",
  "status": "Open",
  "source_updated_at": "2026-12-04T01:00:00.010000Z"
}`)

	execution, err := executionRecord(order, operation, &card)
	if err != nil {
		t.Fatal(err)
	}
	assertPythonJSON(t, "selected execution", execution, `{
  "schema_version": "work-order-execution-v1",
  "source_system_id": "ERP-COMPAT",
  "tenant_id": "12345678-1234-1234-1234-123456789abc",
  "plant_code": "PLANT-COMPAT",
  "work_order_id": "WO-COMPAT",
  "source_record_id": "WO-COMPAT",
  "product_model": "产品<&\u2029",
  "operation_code": "装配\u2028A<&",
  "route_revision": null,
  "batch_no": null,
  "actual_started_at": "2026-12-02",
  "actual_start_precision": "date",
  "reported_at": null,
  "status": "In Process",
  "change_notice_refs": [],
  "source_revision": "erp-5baacd59bf88fd985e663a42b3b431f9bfee712a4cfc73dfe0abec72f9a7",
  "source_updated_at": "2026-12-04T01:00:00.010000Z",
  "execution": {
    "operation_id": "ROW-01",
    "operation_actual_started_at": "2026-12-03T09:10:24.040000+00:00",
    "operation_start_precision": "datetime",
    "operation_status": "Completed",
    "job_card_id": "JC-COMPAT",
    "job_card_actual_started_at": null,
    "job_card_start_precision": null,
    "job_card_status": "Open",
    "job_card_updated_at": "2026-12-04T01:00:00.010000Z"
  }
}`)
}

func TestPythonAdapterSourceAndCursorCompatibility(t *testing.T) {
	config := pythonCompatibilityConfig(t)
	descriptor, err := sourceDescriptor(config)
	if err != nil {
		t.Fatal(err)
	}
	// From Python's erpnext_source_descriptor, including its normalized endpoint.
	assertPythonJSON(t, "source descriptor", descriptor, `{
  "schema_version": "erpnext-live-source-v1",
  "source_kind": "live",
  "tenant_id": "12345678-1234-1234-1234-123456789abc",
  "source_system_id": "ERP-COMPAT",
  "source_contract": "erpnext-read-only-v1:execution-v1",
  "configuration_sha256": "ba529e7be1f75b691c40fbc873384d3d8aa9ab8f23afd42459f642d5c626bf21"
}`)

	plants := map[string]struct{}{"PLANT-COMPAT": {}}
	binding, err := cursorBinding(config, plants, 1, "WO-COMPAT", "ROW-01")
	if err != nil {
		t.Fatal(err)
	}
	if binding != "daa7ed1015e39f4a14f1557b67e7ae08d48b2de31a9d58d77e46f5e91a307dbe" {
		t.Fatalf("Python cursor binding differs: %q", binding)
	}
	// Serialized using the Python adapter's sorted JSON, base64url, and HMAC.
	const pythonCursor = "eyJiaW5kaW5nIjogImRhYTdlZDEwMTVlMzlmNGExNGYxNTU3YjY3ZTdhZTA4ZDQ4YjJkZTMxYTlkNThkNzdlNDZmNWU5MWEzMDdkYmUiLCAibGFzdCI6ICJKQy1DT01QQVQiLCAicGFyZW50X3JldmlzaW9uIjogImVycC02ZDYzOGI1OThiODY2NTQzZTViMDk3NzQxNTYyNDNmYTIwZDAyMDQ0ZTQxZmE3NzAzNjkwNDdhNWJiMmMifQ.b2eac7873077f869b21a68b2d27f4bbd15df09f25a606df1260d7efb36f983d2"
	position, err := decodeCursor(pythonCursor, binding, config.ReadToken, true)
	if err != nil {
		t.Fatal(err)
	}
	if position.Last != "JC-COMPAT" || position.ParentRevision != "erp-6d638b598b866543e5b09774156243fa20d02044e41fa770369047a5bb2c" {
		t.Fatalf("unexpected Python cursor position: %+v", position)
	}
}

func pythonCompatibilityConfig(t *testing.T) adapterConfig {
	t.Helper()
	location, err := time.LoadLocation("Asia/Shanghai")
	if err != nil {
		t.Fatal(err)
	}
	return adapterConfig{
		TenantID:       "12345678-1234-1234-1234-123456789abc",
		SourceSystemID: "ERP-COMPAT",
		BaseURL:        "https://erpnext.example.invalid/",
		CompanyPlants:  map[string]string{"工厂<&\u2028": "PLANT-COMPAT"},
		Timezone:       "Asia/Shanghai",
		Location:       location,
		ReadToken:      "compatibility-fake-read-token-0123456789",
	}
}

func assertPythonJSON(t *testing.T, label string, actual any, expected string) {
	t.Helper()
	raw, err := json.Marshal(actual)
	if err != nil {
		t.Fatal(err)
	}
	var actualValue, expectedValue any
	if err := json.Unmarshal(raw, &actualValue); err != nil {
		t.Fatal(err)
	}
	if err := json.Unmarshal([]byte(expected), &expectedValue); err != nil {
		t.Fatal(err)
	}
	if !reflect.DeepEqual(actualValue, expectedValue) {
		t.Errorf("%s differs from the Python fixture\ngot:  %s\nwant: %s", label, raw, expected)
	}
}
