package main

import (
	"context"
	"os"
	"path/filepath"
	"testing"
)

func TestRunRejectsInvalidDSNWithoutReturningCredentials(t *testing.T) {
	t.Setenv("VECTOR_SYNC_TEST_DATABASE_URL", "postgresql://fixture:sample-password@localhost:invalid/vector_sync_test")
	err := run(context.Background(), []string{"--once"})
	if err == nil || err.Error() != "invalid PostgreSQL connection configuration" {
		t.Fatal("unexpected result for an invalid PostgreSQL DSN")
	}
}

func TestLocalTestDatabase(t *testing.T) {
	for _, tc := range []struct {
		name string
		dsn  string
		want bool
	}{
		{"test database", "postgresql://fixture@127.0.0.1:25432/vector_sync_test", true},
		{"python DSN", "postgresql+psycopg://fixture@localhost/vector_sync_test", true},
		{"business database", "postgresql://fixture@127.0.0.1:25432/knowledge", false},
		{"remote test database", "postgresql://fixture@db.invalid/vector_sync_test", false},
		{"remote fallback", "postgresql://fixture@127.0.0.1,db.invalid/vector_sync_test", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := isLocalTestDatabase(postgresDSN(tc.dsn)); got != tc.want {
				t.Errorf("isLocalTestDatabase() = %v, want %v", got, tc.want)
			}
		})
	}
}

func TestServiceSettingsRequireExplicitCollectionAndPreferTokenFile(t *testing.T) {
	t.Setenv("VECTOR_SYNC_DATABASE_URL", "postgresql+psycopg://fixture@pg/vector_sync_test")
	t.Setenv("VECTOR_SYNC_MILVUS_URI", "http://milvus:19530")
	t.Setenv("VECTOR_SYNC_MILVUS_COLLECTION", "")
	t.Setenv("MILVUS_COLLECTION", "")
	t.Setenv("VECTOR_SYNC_MILVUS_TOKEN", "fixture:other")
	tokenPath := filepath.Join(t.TempDir(), "token")
	if err := os.WriteFile(tokenPath, []byte("fixture:from-file\n"), 0600); err != nil {
		t.Fatal(err)
	}
	t.Setenv("VECTOR_SYNC_MILVUS_TOKEN_FILE", tokenPath)
	if _, err := loadServiceSettings(); err == nil {
		t.Fatal("missing collection was accepted")
	}

	t.Setenv("VECTOR_SYNC_MILVUS_COLLECTION", "vector_sync_worker_test")
	got, err := loadServiceSettings()
	if err != nil {
		t.Fatal(err)
	}
	if got.databaseURL != "postgresql://fixture@pg/vector_sync_test" ||
		got.milvusCollection != "vector_sync_worker_test" || got.milvusToken != "fixture:from-file" {
		t.Fatal("service configuration did not resolve the explicit values")
	}
}
