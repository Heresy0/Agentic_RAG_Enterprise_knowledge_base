package main

import (
	"context"
	"database/sql"
	"errors"
	"flag"
	"fmt"
	"log"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/stdlib"
)

const (
	previewTimeout = 5 * time.Second
	deleteTimeout  = 10 * time.Second
	jobTimeout     = 20 * time.Second
	pollInterval   = time.Second
)

func main() {
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	if err := run(ctx, os.Args[1:]); err != nil {
		stop()
		log.Fatal(err)
	}
	stop()
}

func run(ctx context.Context, args []string) error {
	flags := flag.NewFlagSet("vector-sync-worker", flag.ContinueOnError)
	once := flags.Bool("once", false, "preview one due delete job")
	deleteTest := flags.Bool("delete-test", false, "consume one delete job using test configuration")
	continuous := flags.Bool("run", false, "continuously consume delete jobs using service configuration")
	if err := flags.Parse(args); err != nil {
		if errors.Is(err, flag.ErrHelp) {
			return nil
		}
		return err
	}
	if flags.NArg() != 0 || *once == *continuous || (*continuous && *deleteTest) {
		return errors.New("use --once [--delete-test] or --run")
	}

	settings, err := loadWorkerSettings(*continuous, *deleteTest)
	if err != nil {
		return err
	}
	dbConfig, err := pgx.ParseConfig(settings.databaseURL)
	if err != nil {
		return errors.New("invalid PostgreSQL connection configuration")
	}
	db := sql.OpenDB(stdlib.GetConnector(*dbConfig))
	defer db.Close()

	if !*continuous && !*deleteTest {
		previewCtx, cancel := context.WithTimeout(ctx, previewTimeout)
		defer cancel()
		return previewOnce(previewCtx, db)
	}

	milvus, err := newMilvusClient(settings.milvusURI, settings.milvusCollection, settings.milvusToken, deleteTimeout)
	if err != nil {
		return err
	}
	if *deleteTest {
		jobCtx, cancel := context.WithTimeout(ctx, jobTimeout)
		defer cancel()
		processed, err := processOnce(jobCtx, db, milvus.delete, deleteTimeout, nil)
		if err == nil && !processed {
			fmt.Println("no due delete job")
		}
		return err
	}

	var metrics *vectorWorkerMetrics
	var recordAttempt func(operation, outcome string, elapsed time.Duration)
	if address := strings.TrimSpace(os.Getenv("VECTOR_SYNC_METRICS_ADDR")); address != "" {
		metrics = newVectorWorkerMetrics()
		stopMetrics, err := startMetricsServer(address, metrics.handler())
		if err != nil {
			return err
		}
		defer stopMetrics()
		recordAttempt = metrics.recordAttempt
	}

	log.Print("vector sync delete worker started")
	for ctx.Err() == nil {
		jobCtx, cancel := context.WithTimeout(ctx, jobTimeout)
		processed, err := processOnce(jobCtx, db, milvus.delete, deleteTimeout, recordAttempt)
		cancel()
		if ctx.Err() != nil {
			break
		}
		if metrics != nil {
			metrics.recordPoll(processed, err)
		}
		if err != nil {
			log.Printf("vector sync iteration: %v", err)
		}
		if processed && err == nil {
			continue
		}
		select {
		case <-ctx.Done():
		case <-time.After(pollInterval):
		}
	}
	log.Print("vector sync delete worker stopped")
	return nil
}

func previewOnce(ctx context.Context, db *sql.DB) error {
	tx, err := db.BeginTx(ctx, nil)
	if err != nil {
		return fmt.Errorf("begin claim transaction: %w", err)
	}
	defer tx.Rollback()

	job, found, err := claimDeleteJob(ctx, tx)
	if err != nil {
		return err
	}
	if !found {
		fmt.Println("no due delete job")
		return nil
	}

	filter, err := job.filter()
	if err != nil {
		return fmt.Errorf("invalid job %s: %w", job.ID, err)
	}

	fmt.Printf("job=%s attempts=%d\nfilter=%s\n", job.ID, job.AttemptCount, filter)
	return nil
}
