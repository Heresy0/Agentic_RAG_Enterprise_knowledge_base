package main

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
)

const claimDeleteSQL = `
SELECT id::text, tenant_id::text, knowledge_base_id::text,
	document_id::text, payload::text, attempt_count
FROM vector_sync_jobs
WHERE operation = 'delete'
	AND status = 'queued'
	AND available_at <= now()
ORDER BY created_at, id
LIMIT 1
FOR UPDATE SKIP LOCKED`

type claimedDeleteJob struct {
	ID           string
	AttemptCount int
	deleteJob
}

func claimDeleteJob(ctx context.Context, tx *sql.Tx) (claimedDeleteJob, bool, error) {
	var job claimedDeleteJob
	var payload string

	err := tx.QueryRowContext(ctx, claimDeleteSQL).Scan(
		&job.ID, &job.TenantID, &job.KnowledgeBaseID,
		&job.DocumentID, &payload, &job.AttemptCount,
	)
	if errors.Is(err, sql.ErrNoRows) {
		return claimedDeleteJob{}, false, nil
	}
	if err != nil {
		return claimedDeleteJob{}, false, fmt.Errorf("claim deletion job: %w", err)
	}

	job.Payload = []byte(payload)
	return job, true, nil
}
