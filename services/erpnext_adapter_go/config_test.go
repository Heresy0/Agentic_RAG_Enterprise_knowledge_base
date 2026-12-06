package main

import (
	"encoding/json"
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestLoadAdapterConfig(t *testing.T) {
	const readToken = "fixture-adapter-read-token-000000001"
	const apiKey = "fixture-api-key"
	const apiSecret = "fixture-api-secret"

	for _, tc := range []struct {
		name  string
		url   string
		token string
		field string
		ok    bool
	}{
		{name: "configured site", url: "http://frontend:8080/", token: readToken, ok: true},
		{name: "upstream HTTPS", url: "https://erp.example.invalid", token: readToken, ok: true},
		{name: "external cleartext", url: "http://erp.example.invalid", token: readToken},
		{name: "URL credentials", url: "https://fixture:fixture@erp.example.invalid", token: readToken},
		{name: "URL query", url: "https://erp.example.invalid?key=fixture", token: readToken},
		{name: "short token", url: "http://frontend:8080", token: "short"},
		{name: "credentials from JSON", url: "http://frontend:8080", token: readToken, field: "api_secret"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			document := map[string]any{
				"tenant_id":        "AAAAAAAA-1111-4111-8111-111111111111",
				"source_system_id": "erp-fixture",
				"base_url":         tc.url,
				"company_plants":   map[string]string{"工厂一": "P01", "工厂二": "P02"},
			}
			if tc.field != "" {
				document[tc.field] = apiSecret
			}
			raw, err := json.Marshal(document)
			if err != nil {
				t.Fatal(err)
			}
			configPath := filepath.Join(t.TempDir(), "adapter.json")
			if err := os.WriteFile(configPath, raw, 0600); err != nil {
				t.Fatal(err)
			}
			t.Setenv("ERPNEXT_ADAPTER_CONFIG", configPath)
			t.Setenv("ERPNEXT_API_KEY", apiKey)
			t.Setenv("ERPNEXT_API_SECRET", apiSecret)
			t.Setenv("ERP_ADAPTER_READ_TOKEN", tc.token)

			config, err := loadConfig()
			if !tc.ok {
				if !errors.Is(err, errInvalidConfig) {
					t.Fatalf("invalid configuration error = %v", err)
				}
				return
			}
			if err != nil {
				t.Fatal(err)
			}
			if config.BaseURL != tc.url || config.TenantID != "aaaaaaaa-1111-4111-8111-111111111111" ||
				config.Location == nil || config.Location.String() != "Asia/Shanghai" ||
				config.ReadToken != readToken || config.CompanyPlants["工厂二"] != "P02" {
				t.Fatal("loaded adapter configuration differs from the fixture")
			}
			serialized, err := json.Marshal(config)
			if err != nil {
				t.Fatal(err)
			}
			for _, secret := range []string{readToken, apiKey, apiSecret} {
				if strings.Contains(string(serialized), secret) {
					t.Fatal("serialized configuration contains a credential")
				}
			}
		})
	}
}
