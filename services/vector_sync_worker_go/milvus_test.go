package main

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"
)

const testMilvusFilter = `tenant_id == "00000000-0000-0000-0000-000000000001" and knowledge_base_id in ["00000000-0000-0000-0000-000000000002"] and document_id == "00000000-0000-0000-0000-000000000003"`

type milvusRoundTripper func(*http.Request) (*http.Response, error)

func (f milvusRoundTripper) RoundTrip(request *http.Request) (*http.Response, error) {
	return f(request)
}

func TestMilvusDeleteRESTRequest(t *testing.T) {
	for _, test := range []struct {
		name, uri, path, token string
	}{
		{name: "docker endpoint", uri: "http://milvus:19530", path: "/v2/vectordb/entities/delete", token: "fixture:milvus-key"},
		{name: "gateway prefix", uri: "https://milvus.example.invalid/managed/", path: "/managed/v2/vectordb/entities/delete"},
	} {
		t.Run(test.name, func(t *testing.T) {
			client, err := newMilvusClient(test.uri, "vector_cleanup_test", test.token, time.Second)
			if err != nil {
				t.Fatal(err)
			}
			if client.httpClient.Timeout != time.Second {
				t.Fatalf("client timeout = %s", client.httpClient.Timeout)
			}

			calls := 0
			client.httpClient.Transport = milvusRoundTripper(func(request *http.Request) (*http.Response, error) {
				calls++
				if request.Method != http.MethodPost || request.URL.Path != test.path || request.URL.RawQuery != "" {
					t.Fatalf("unexpected delete request: %s %s", request.Method, request.URL.Path)
				}
				auth := ""
				if test.token != "" {
					auth = "Bearer " + test.token
				}
				if request.Header.Get("Content-Type") != "application/json" ||
					request.Header.Get("Authorization") != auth {
					t.Fatalf("unexpected delete request headers")
				}
				var body map[string]string
				defer request.Body.Close()
				if err := json.NewDecoder(request.Body).Decode(&body); err != nil {
					t.Fatal(err)
				}
				if len(body) != 2 || body["collectionName"] != "vector_cleanup_test" || body["filter"] != testMilvusFilter {
					t.Fatalf("unexpected delete body: %+v", body)
				}
				return milvusResponse(http.StatusOK, `{"code":0,"data":{}}`), nil
			})
			if err := client.delete(context.Background(), testMilvusFilter); err != nil {
				t.Fatal(err)
			}
			if calls != 1 {
				t.Fatalf("delete requests = %d, want 1", calls)
			}
		})
	}
}

func TestMilvusDeleteRejectsUnsafeConfiguration(t *testing.T) {
	for _, test := range []struct {
		name, uri, collection string
		timeout               time.Duration
	}{
		{"wrong scheme", "ftp://milvus:19530", "vectors", time.Second},
		{"missing host", "https:///milvus", "vectors", time.Second},
		{"URL credential", "http://user:private-password@milvus:19530", "vectors", time.Second},
		{"URL query", "http://milvus:19530?token=private-password", "vectors", time.Second},
		{"URL fragment", "http://milvus:19530#private-password", "vectors", time.Second},
		{"invalid port", "http://milvus:90000", "vectors", time.Second},
		{"invalid collection", "http://milvus:19530", "private-password", time.Second},
		{"missing timeout", "http://milvus:19530", "vectors", 0},
	} {
		t.Run(test.name, func(t *testing.T) {
			_, err := newMilvusClient(test.uri, test.collection, "", test.timeout)
			if err == nil || strings.Contains(err.Error(), "private-password") {
				t.Fatalf("expected a redacted configuration error, got %v", err)
			}
		})
	}
}

func TestMilvusDeleteRejectsEmptyFilterBeforeHTTP(t *testing.T) {
	client, err := newMilvusClient("http://milvus:19530", "vectors", "", time.Second)
	if err != nil {
		t.Fatal(err)
	}
	client.httpClient.Transport = milvusRoundTripper(func(*http.Request) (*http.Response, error) {
		t.Fatal("empty filter reached Milvus")
		return nil, nil
	})
	if err := client.delete(context.Background(), " \t\n"); err == nil {
		t.Fatal("empty filter was accepted")
	}
}

func TestMilvusDeleteRejectsInvalidResponsesAndRedirects(t *testing.T) {
	const hidden = "private-response-or-token"
	for _, test := range []struct {
		name, body string
		status     int
		transport  error
		want       string
	}{
		{name: "HTTP failure", body: hidden, status: http.StatusInternalServerError, want: "HTTP 500"},
		{name: "redirect", status: http.StatusTemporaryRedirect, want: "HTTP 307"},
		{name: "Milvus failure", body: `{"code":1800,"message":"` + hidden + `"}`, status: http.StatusOK, want: "code 1800"},
		{name: "missing code", body: `{"data":{}}`, status: http.StatusOK, want: "invalid Milvus delete response"},
		{name: "null code", body: `{"code":null}`, status: http.StatusOK, want: "invalid Milvus delete response"},
		{name: "malformed response", body: `{"code":0}{}`, status: http.StatusOK, want: "invalid Milvus delete response"},
		{name: "oversize response", body: strings.Repeat("x", maxMilvusResponseBytes+1), status: http.StatusOK, want: "cannot read Milvus delete response"},
		{name: "transport failure", transport: errors.New(hidden), want: "Milvus delete request failed"},
	} {
		t.Run(test.name, func(t *testing.T) {
			client, err := newMilvusClient("http://milvus:19530", "vectors", hidden, time.Second)
			if err != nil {
				t.Fatal(err)
			}
			calls := 0
			client.httpClient.Transport = milvusRoundTripper(func(request *http.Request) (*http.Response, error) {
				calls++
				if calls != 1 {
					t.Fatal("Milvus delete was retried or redirected")
				}
				request.Body.Close()
				if test.transport != nil {
					return nil, test.transport
				}
				response := milvusResponse(test.status, test.body)
				if test.status == http.StatusTemporaryRedirect {
					response.Header.Set("Location", "http://other.invalid/v2/vectordb/entities/delete")
				}
				return response, nil
			})
			err = client.delete(context.Background(), testMilvusFilter)
			if err == nil || !strings.Contains(err.Error(), test.want) || strings.Contains(err.Error(), hidden) {
				t.Fatalf("want redacted error containing %q, got %v", test.want, err)
			}
			if calls != 1 {
				t.Fatalf("delete requests = %d, want 1", calls)
			}
		})
	}
}

func milvusResponse(status int, body string) *http.Response {
	return &http.Response{
		StatusCode: status,
		Header:     make(http.Header),
		Body:       io.NopCloser(strings.NewReader(body)),
	}
}
