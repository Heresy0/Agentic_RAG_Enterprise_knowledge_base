package main

import (
	"context"
	"errors"
	"fmt"
	"log"
	"net"
	"net/http"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/collectors"
	"github.com/prometheus/client_golang/prometheus/promhttp"
)

const metricsNamespace = "enterprise_vector_sync_worker"

type vectorWorkerMetrics struct {
	registry    *prometheus.Registry
	polls       *prometheus.CounterVec
	lastPoll    prometheus.Gauge
	jobAttempts *prometheus.CounterVec
	jobDuration *prometheus.HistogramVec
}

func newVectorWorkerMetrics() *vectorWorkerMetrics {
	m := &vectorWorkerMetrics{
		registry: prometheus.NewRegistry(),
		polls: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace, Name: "polls_total",
			Help: "Queue polling iterations by outcome.",
		}, []string{"outcome"}),
		lastPoll: prometheus.NewGauge(prometheus.GaugeOpts{
			Namespace: metricsNamespace, Name: "last_successful_poll_timestamp_seconds",
			Help: "Unix timestamp of the last completed queue poll without a transaction error.",
		}),
		jobAttempts: prometheus.NewCounterVec(prometheus.CounterOpts{
			Namespace: metricsNamespace, Name: "job_attempts_total",
			Help: "Committed job attempts by operation and persisted outcome.",
		}, []string{"operation", "outcome"}),
		jobDuration: prometheus.NewHistogramVec(prometheus.HistogramOpts{
			Namespace: metricsNamespace, Name: "job_attempt_duration_seconds",
			Help:    "Elapsed time from job claim to committed job state.",
			Buckets: []float64{0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 60},
		}, []string{"operation"}),
	}
	m.registry.MustRegister(m.polls, m.lastPoll, m.jobAttempts, m.jobDuration,
		collectors.NewGoCollector(),
		collectors.NewProcessCollector(collectors.ProcessCollectorOpts{}))

	for _, outcome := range []string{"processed", "empty", "error"} {
		m.polls.WithLabelValues(outcome)
	}
	for _, outcome := range []string{"succeeded", "retry", "failed"} {
		m.jobAttempts.WithLabelValues("delete", outcome)
	}
	m.jobDuration.WithLabelValues("delete")
	return m
}

func (m *vectorWorkerMetrics) recordPoll(processed bool, err error) {
	if err != nil {
		m.polls.WithLabelValues("error").Inc()
		return
	}
	outcome := "empty"
	if processed {
		outcome = "processed"
	}
	m.polls.WithLabelValues(outcome).Inc()
	m.lastPoll.SetToCurrentTime()
}

func (m *vectorWorkerMetrics) recordAttempt(operation, outcome string, elapsed time.Duration) {
	m.jobAttempts.WithLabelValues(operation, outcome).Inc()
	m.jobDuration.WithLabelValues(operation).Observe(elapsed.Seconds())
}

func (m *vectorWorkerMetrics) handler() http.Handler {
	mux := http.NewServeMux()
	mux.Handle("GET /metrics", promhttp.HandlerFor(m.registry, promhttp.HandlerOpts{}))
	return mux
}

func startMetricsServer(address string, handler http.Handler) (func(), error) {
	listener, err := net.Listen("tcp", address)
	if err != nil {
		return nil, fmt.Errorf("listen for vector worker metrics: %w", err)
	}
	server := &http.Server{
		Handler:           handler,
		ReadHeaderTimeout: 5 * time.Second,
		WriteTimeout:      10 * time.Second,
		IdleTimeout:       30 * time.Second,
	}
	go func() {
		if err := server.Serve(listener); err != nil && !errors.Is(err, http.ErrServerClosed) {
			log.Printf("vector worker metrics server: %v", err)
		}
	}()
	return func() {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		if err := server.Shutdown(ctx); err != nil {
			server.Close()
		}
	}, nil
}
