package main

import (
	"encoding/json"
	"strings"
	"testing"
)

func TestDeleteJobFilter(t *testing.T) {
	job := deleteJob{
		TenantID:        "00000000-0000-0000-0000-000000000001",
		KnowledgeBaseID: "00000000-0000-0000-0000-000000000002",
		DocumentID:      "00000000-0000-0000-0000-000000000003",
	}

	job.Payload = json.RawMessage(`{"generation":"0123456789abcdef0123456789abcdef"}`)
	expr, err := job.filter()
	if err != nil || !strings.HasSuffix(expr, ` and generation == "0123456789abcdef0123456789abcdef"`) {
		t.Fatalf("old generation filter = %q, error = %v", expr, err)
	}

	job.Payload = json.RawMessage(`{"generation":null}`)
	expr, err = job.filter()
	if err != nil || strings.Contains(expr, "generation") || !strings.Contains(expr, "document_id") {
		t.Fatalf("document filter = %q, error = %v", expr, err)
	}

	for _, raw := range []string{`{}`, `{"generation":""}`, `{"generation":23}`, `{"generation":null,"generation":null}`} {
		job.Payload = json.RawMessage(raw)
		if _, err := job.filter(); err == nil {
			t.Errorf("accepted invalid payload %s", raw)
		}
	}
}
