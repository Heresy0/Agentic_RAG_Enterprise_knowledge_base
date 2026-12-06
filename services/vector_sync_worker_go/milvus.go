package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"regexp"
	"strconv"
	"strings"
	"time"
)

const milvusDeletePath = "v2/vectordb/entities/delete"
const maxMilvusResponseBytes = 1 << 20

var milvusCollectionPattern = regexp.MustCompile(`^[A-Za-z_][A-Za-z0-9_]{0,254}$`)

type milvusClient struct {
	endpoint   string
	collection string
	token      string
	httpClient *http.Client
}

func newMilvusClient(uri, collection, token string, timeout time.Duration) (*milvusClient, error) {
	uri = strings.TrimSpace(uri)
	base, err := url.Parse(uri)
	if err != nil || (base.Scheme != "http" && base.Scheme != "https") ||
		base.Hostname() == "" || base.User != nil || base.ForceQuery ||
		base.RawQuery != "" || strings.ContainsAny(uri, "#\\") {
		return nil, errors.New("invalid Milvus HTTP(S) base URI")
	}
	if port := base.Port(); port != "" {
		number, err := strconv.ParseUint(port, 10, 16)
		if err != nil || number == 0 {
			return nil, errors.New("invalid Milvus HTTP(S) base URI")
		}
	}
	collection = strings.TrimSpace(collection)
	if !milvusCollectionPattern.MatchString(collection) {
		return nil, errors.New("invalid Milvus collection name")
	}
	if timeout <= 0 {
		return nil, errors.New("Milvus timeout must be positive")
	}
	token = strings.TrimSpace(token)
	if strings.ContainsAny(token, "\r\n") {
		return nil, errors.New("invalid Milvus credential")
	}

	connectTimeout := min(3*time.Second, timeout)
	dialer := &net.Dialer{Timeout: connectTimeout, KeepAlive: 30 * time.Second}
	return &milvusClient{
		endpoint:   base.JoinPath(milvusDeletePath).String(),
		collection: collection,
		token:      token,
		httpClient: &http.Client{
			Timeout: timeout,
			Transport: &http.Transport{
				DialContext:         dialer.DialContext,
				TLSHandshakeTimeout: connectTimeout,
				IdleConnTimeout:     30 * time.Second,
			},
			CheckRedirect: func(*http.Request, []*http.Request) error {
				return http.ErrUseLastResponse
			},
		},
	}, nil
}

func (c *milvusClient) delete(ctx context.Context, filter string) error {
	if strings.TrimSpace(filter) == "" {
		return errors.New("Milvus delete filter is empty")
	}
	body, err := json.Marshal(struct {
		CollectionName string `json:"collectionName"`
		Filter         string `json:"filter"`
	}{CollectionName: c.collection, Filter: filter})
	if err != nil {
		return errors.New("cannot encode Milvus delete request")
	}
	request, err := http.NewRequestWithContext(ctx, http.MethodPost, c.endpoint, bytes.NewReader(body))
	if err != nil {
		return errors.New("cannot construct Milvus delete request")
	}
	request.Header.Set("Content-Type", "application/json")
	request.Header.Set("Accept", "application/json")
	if c.token != "" {
		request.Header.Set("Authorization", "Bearer "+c.token)
	}

	response, err := c.httpClient.Do(request)
	if err != nil {
		if ctx.Err() != nil {
			return ctx.Err()
		}
		return errors.New("Milvus delete request failed")
	}
	defer response.Body.Close()

	if response.StatusCode != http.StatusOK {
		return fmt.Errorf("Milvus delete returned HTTP %d", response.StatusCode)
	}
	data, err := io.ReadAll(io.LimitReader(response.Body, maxMilvusResponseBytes+1))
	if err != nil || len(data) > maxMilvusResponseBytes {
		return errors.New("cannot read Milvus delete response")
	}
	var result struct {
		Code *int `json:"code"`
	}
	if err := json.Unmarshal(data, &result); err != nil || result.Code == nil {
		return errors.New("invalid Milvus delete response")
	}
	if *result.Code != 0 {
		return fmt.Errorf("Milvus delete rejected with code %d", *result.Code)
	}
	return nil
}
