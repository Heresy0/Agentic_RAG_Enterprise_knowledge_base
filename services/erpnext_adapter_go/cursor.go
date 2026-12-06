package main

import (
	"crypto/hmac"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"sort"
	"strings"
)

var errInvalidCursor = errors.New("invalid pagination cursor")

type cursorData struct {
	Binding        string `json:"binding"`
	Last           string `json:"last"`
	ParentRevision string `json:"parent_revision,omitempty"`
}

// The cursor belongs to a specific source, plant scope, page size and selection.
func cursorBinding(config adapterConfig, plants map[string]struct{}, limit int, orderID, operationID string) (string, error) {
	plantCodes := make([]string, 0, len(plants))
	for plant := range plants {
		plantCodes = append(plantCodes, plant)
	}
	sort.Strings(plantCodes)

	value := map[string]any{
		"tenant":    config.TenantID,
		"source":    config.SourceSystemID,
		"endpoint":  config.BaseURL,
		"companies": config.CompanyPlants,
		"timezone":  config.Timezone,
		"plants":    plantCodes,
		"limit":     limit,
	}
	if orderID != "" {
		value["kind"] = "job-cards"
		value["work_order_id"] = orderID
		value["operation_id"] = operationID
	}
	return canonicalDigest(value)
}

func encodeCursor(last, parentRevision, binding, token string) (*string, error) {
	if last == "" {
		return nil, nil
	}
	raw, err := json.Marshal(cursorData{
		Binding:        binding,
		Last:           last,
		ParentRevision: parentRevision,
	})
	if err != nil {
		return nil, err
	}
	payload := base64.RawURLEncoding.EncodeToString(raw)
	wire := payload + "." + hex.EncodeToString(cursorMAC(payload, token))
	return &wire, nil
}

func decodeCursor(wire, binding, token string, withParent bool) (cursorData, error) {
	if wire == "" {
		return cursorData{}, nil
	}
	payload, signature, ok := strings.Cut(wire, ".")
	if !ok || len(wire) > 1024 {
		return cursorData{}, errInvalidCursor
	}
	mac, err := hex.DecodeString(signature)
	if err != nil || !hmac.Equal(mac, cursorMAC(payload, token)) {
		return cursorData{}, errInvalidCursor
	}
	raw, err := base64.RawURLEncoding.Strict().DecodeString(payload)
	if err != nil {
		return cursorData{}, errInvalidCursor
	}
	var data cursorData
	if err := json.Unmarshal(raw, &data); err != nil ||
		data.Binding != binding || !workOrderIDPattern.MatchString(data.Last) {
		return cursorData{}, errInvalidCursor
	}
	if withParent && !workOrderIDPattern.MatchString(data.ParentRevision) ||
		!withParent && data.ParentRevision != "" {
		return cursorData{}, errInvalidCursor
	}
	return data, nil
}

func cursorMAC(payload, token string) []byte {
	mac := hmac.New(sha256.New, []byte(token))
	mac.Write([]byte(payload))
	return mac.Sum(nil)
}
