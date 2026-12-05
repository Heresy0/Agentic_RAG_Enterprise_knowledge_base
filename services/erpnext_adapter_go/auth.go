package main

import (
	"crypto/subtle"
	"net/http"
	"strings"
)

type sourceAuth struct {
	readToken     string
	tenantID      string
	allowedPlants map[string]struct{}
}

func newSourceAuth(config adapterConfig) *sourceAuth {
	plants := make(map[string]struct{}, len(config.CompanyPlants))
	for _, plant := range config.CompanyPlants {
		plants[plant] = struct{}{}
	}
	return &sourceAuth{readToken: config.ReadToken, tenantID: config.TenantID, allowedPlants: plants}
}

func (a *sourceAuth) authorize(r *http.Request) (map[string]struct{}, int) {
	token, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
	if !ok || a.readToken == "" || len(token) > 512 ||
		subtle.ConstantTimeCompare([]byte(token), []byte(a.readToken)) != 1 {
		return nil, http.StatusUnauthorized
	}

	tenant, ok := normalizeTenantID(r.Header.Get("X-MES-Tenant"))
	if !ok || tenant != a.tenantID {
		return nil, http.StatusNotFound
	}

	rawPlants := r.Header.Get("X-MES-Plants")
	if rawPlants == "" || len(rawPlants) > 6500 {
		return nil, http.StatusNotFound
	}
	plants := make(map[string]struct{})
	for _, plant := range strings.Split(rawPlants, ",") {
		if _, allowed := a.allowedPlants[plant]; plant == "" || !allowed {
			return nil, http.StatusNotFound
		}
		plants[plant] = struct{}{}
	}
	return plants, http.StatusOK
}
