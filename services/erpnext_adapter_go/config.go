package main

import (
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"
	_ "time/tzdata"
	"unicode"
	"unicode/utf8"
)

const erpSiteTimezone = "Asia/Shanghai"

var errInvalidConfig = errors.New("ERPNext适配配置或凭据无效")

type adapterConfig struct {
	TenantID       string            `json:"tenant_id"`
	SourceSystemID string            `json:"source_system_id"`
	BaseURL        string            `json:"base_url"`
	CompanyPlants  map[string]string `json:"company_plants"`
	Timezone       string            `json:"site_timezone"`
	APIKey         string            `json:"-"`
	APISecret      string            `json:"-"`
	ReadToken      string            `json:"-"`
	Location       *time.Location    `json:"-"`
}

func loadConfig() (adapterConfig, error) {
	file, err := os.Open(os.Getenv("ERPNEXT_ADAPTER_CONFIG"))
	if err != nil {
		return adapterConfig{}, errInvalidConfig
	}
	defer file.Close()

	const maxConfigBytes = 64 << 10
	data, err := io.ReadAll(io.LimitReader(file, maxConfigBytes+1))
	if err != nil || len(data) > maxConfigBytes || !utf8.Valid(data) {
		return adapterConfig{}, errInvalidConfig
	}
	config := adapterConfig{Timezone: erpSiteTimezone}
	decoder := json.NewDecoder(strings.NewReader(string(data)))
	decoder.DisallowUnknownFields()
	if err := decoder.Decode(&config); err != nil {
		return adapterConfig{}, errInvalidConfig
	}
	var extra json.RawMessage
	if err := decoder.Decode(&extra); err != io.EOF {
		return adapterConfig{}, errInvalidConfig
	}

	tenantID, ok := normalizeTenantID(config.TenantID)
	if !ok || !workOrderIDPattern.MatchString(config.SourceSystemID) ||
		!validERPBaseURL(config.BaseURL) || config.Timezone != erpSiteTimezone ||
		len(config.CompanyPlants) == 0 || len(config.CompanyPlants) > 20 {
		return adapterConfig{}, errInvalidConfig
	}
	config.TenantID = tenantID
	for company, plant := range config.CompanyPlants {
		if company == "" || utf8.RuneCountInString(company) > 80 || !workOrderIDPattern.MatchString(plant) {
			return adapterConfig{}, errInvalidConfig
		}
	}

	config.APIKey = os.Getenv("ERPNEXT_API_KEY")
	config.APISecret = os.Getenv("ERPNEXT_API_SECRET")
	config.ReadToken = os.Getenv("ERP_ADAPTER_READ_TOKEN")
	if !validSecret(config.APIKey, 10) || !validSecret(config.APISecret, 10) || !validSecret(config.ReadToken, 32) {
		return adapterConfig{}, errInvalidConfig
	}

	config.Location, err = time.LoadLocation(config.Timezone)
	if err != nil {
		return adapterConfig{}, errInvalidConfig
	}
	return config, nil
}

func normalizeTenantID(value string) (string, bool) {
	value = strings.TrimPrefix(value, "urn:uuid:")
	if strings.HasPrefix(value, "{") && strings.HasSuffix(value, "}") {
		value = value[1 : len(value)-1]
	}
	if len(value) == 36 && value[8] == '-' && value[13] == '-' && value[18] == '-' && value[23] == '-' {
		value = strings.ReplaceAll(value, "-", "")
	}
	if len(value) != 32 {
		return "", false
	}
	if _, err := hex.DecodeString(value); err != nil {
		return "", false
	}
	value = strings.ToLower(value)
	return value[:8] + "-" + value[8:12] + "-" + value[12:16] + "-" + value[16:20] + "-" + value[20:], true
}

func validERPBaseURL(raw string) bool {
	if raw == "" || utf8.RuneCountInString(raw) > 500 || strings.ContainsAny(raw, "\\?#") ||
		strings.IndexFunc(raw, unicode.IsSpace) >= 0 {
		return false
	}
	endpoint, err := url.Parse(raw)
	if err != nil || endpoint.Hostname() == "" || endpoint.User != nil ||
		(endpoint.EscapedPath() != "" && endpoint.EscapedPath() != "/") {
		return false
	}
	if port := endpoint.Port(); port != "" {
		if _, err := strconv.ParseUint(port, 10, 16); err != nil {
			return false
		}
	}
	if endpoint.Scheme == "https" {
		return true
	}
	if endpoint.Scheme != "http" {
		return false
	}
	switch strings.ToLower(endpoint.Hostname()) {
	case "frontend", "127.0.0.1", "localhost", "::1":
		return true
	default:
		return false
	}
}

func validSecret(value string, minimum int) bool {
	if len(value) < minimum || len(value) > 512 {
		return false
	}
	for _, character := range value {
		if character < '!' || character > '~' {
			return false
		}
	}
	return true
}
