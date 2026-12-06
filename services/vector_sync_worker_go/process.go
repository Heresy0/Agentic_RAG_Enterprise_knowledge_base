package main

import (
	"context"
	"database/sql"
	"errors"
	"fmt"
	"log"
	"time"
)

const (
	maxDeleteAttempts = 10

	deleteSucceededSQL = `
UPDATE vector_sync_jobs
SET status = 'succeeded',
	attempt_count = attempt_count + 1,
	payload = '{}'::json,
	last_error = NULL,
	updated_at = now()
WHERE id = $1::uuid AND operation = 'delete' AND status = 'queued'`

	deleteFailedSQL = `
UPDATE vector_sync_jobs
SET status = $2,
	attempt_count = attempt_count + 1,
	last_error = $3,
	available_at = now() + $4::int * interval '1 second',
	updated_at = now()
WHERE id = $1::uuid AND operation = 'delete' AND status = 'queued'`
)

// processOnce holds the claim lock until the remote attempt and state update
// finish. If the transaction rolls back, replay will use the same scoped filter.
func processOnce(
	ctx context.Context,
	db *sql.DB,
	deleteVectors func(context.Context, string) error,
	deleteTimeout time.Duration,
	recordAttempt func(operation, outcome string, elapsed time.Duration),
) (bool, error) {
	if deleteVectors == nil || deleteTimeout <= 0 {
		return false, errors.New("vector deletion requires a client and a positive timeout")
	}

	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return false, fmt.Errorf("begin delete transaction: %w", err)
	}
	defer tx.Rollback()

	job, found, err := claimDeleteJob(ctx, tx)
	if err != nil || !found {
		return false, err
	}
	started := time.Now()
	if err := ctx.Err(); err != nil {
		return false, err
	}

	errorKind := ""
	filter, err := job.filter()
	if err != nil {
		errorKind = "InvalidDeleteJob"
	} else {
		attemptCtx, cancel := context.WithTimeout(ctx, deleteTimeout)
		deleteErr := deleteVectors(attemptCtx, filter)
		deadlineExceeded := errors.Is(attemptCtx.Err(), context.DeadlineExceeded) ||
			errors.Is(deleteErr, context.DeadlineExceeded)
		cancel()
		switch {
		case deadlineExceeded:
			errorKind = "MilvusDeleteTimeout"
		case deleteErr != nil:
			errorKind = "MilvusDeleteFailed"
		}
	}
	// A request timeout can be recorded using the still-active transaction.
	// A canceled transaction must roll back and allow the job to be replayed.
	if err := ctx.Err(); err != nil {
		return false, err
	}

	var result sql.Result
	status := "succeeded"
	attempt := job.AttemptCount + 1
	if errorKind == "" {
		result, err = tx.ExecContext(ctx, deleteSucceededSQL, job.ID)
	} else {
		status = "queued"
		if attempt >= maxDeleteAttempts {
			status = "failed"
		}
		retrySeconds := min(60, attempt*5)
		result, err = tx.ExecContext(ctx, deleteFailedSQL, job.ID, status, errorKind, retrySeconds)
	}
	if err != nil {
		return false, fmt.Errorf("update delete job state: %w", err)
	}
	updated, err := result.RowsAffected()
	if err != nil {
		return false, fmt.Errorf("read delete job update count: %w", err)
	}
	if updated != 1 {
		return false, errors.New("claimed delete job state was not updated")
	}
	if err := tx.Commit(); err != nil {
		return false, fmt.Errorf("commit delete transaction: %w", err)
	}

	if recordAttempt != nil {
		outcome := status
		if status == "queued" {
			outcome = "retry"
		}
		recordAttempt("delete", outcome, time.Since(started))
	}
	if errorKind != "" {
		log.Printf("event=vector_sync.delete_failure job=%s status=%s attempt=%d error_type=%s",
			job.ID, status, attempt, errorKind)
	}
	return true, nil
}
