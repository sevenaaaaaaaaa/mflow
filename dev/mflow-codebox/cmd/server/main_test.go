package main

import (
	"bytes"
	"net/http"
	"net/http/httptest"
	"testing"
)

func TestExecHandlerDisabled(t *testing.T) {
	req := httptest.NewRequest(http.MethodPost, "/api/exec", bytes.NewBufferString(`{"cmd":"id"}`))
	w := httptest.NewRecorder()
	execHandler(w, req)
	if w.Code != http.StatusForbidden {
		t.Fatalf("expected 403 Forbidden for /api/exec, got %d (%s)", w.Code, w.Body.String())
	}

	reqGet := httptest.NewRequest(http.MethodGet, "/api/exec", nil)
	wGet := httptest.NewRecorder()
	execHandler(wGet, reqGet)
	if wGet.Code != http.StatusMethodNotAllowed {
		t.Fatalf("expected 405 for GET /api/exec, got %d", wGet.Code)
	}
}

func TestSanitizeWorkspaceFile(t *testing.T) {
	okCases := map[string]string{
		"/workspace/draft.md":         "/workspace/draft.md",
		"sub/draft.md":                "/workspace/sub/draft.md",
		"/workspace/a/../b/article.md": "/workspace/b/article.md",
	}
	for in, want := range okCases {
		got, err := sanitizeWorkspaceFile(in)
		if err != nil {
			t.Fatalf("sanitizeWorkspaceFile(%q) unexpected error: %v", in, err)
		}
		if got != want {
			t.Fatalf("sanitizeWorkspaceFile(%q) = %q, want %q", in, got, want)
		}
	}

	badCases := []string{
		"",
		"   ",
		"/etc/passwd",
		"../etc/passwd",
		"/workspace/../../etc/passwd",
		"/workspace",
		"--evil-flag",
		"/workspace/foo\x00bar",
		"/workspace/foo\nbar",
	}
	for _, in := range badCases {
		if got, err := sanitizeWorkspaceFile(in); err == nil {
			t.Fatalf("sanitizeWorkspaceFile(%q) expected error, got %q", in, got)
		}
	}
}

func TestHooksRunHandlerRejectsBadInput(t *testing.T) {
	cases := []struct {
		name string
		path string
		body string
		code int
	}{
		{"traversal", "/api/hooks/pre-write", `{"file":"../etc/passwd"}`, http.StatusBadRequest},
		{"flag_injection", "/api/hooks/pre-write", `{"file":"--help"}`, http.StatusBadRequest},
		{"bad_id", "/api/hooks/pre-import", `{"file":"/workspace/a.md","id":"; rm -rf /"}`, http.StatusBadRequest},
		{"unknown_hook", "/api/hooks/evil", `{"file":"/workspace/a.md"}`, http.StatusBadRequest},
		{"bad_json", "/api/hooks/pre-write", `{broken`, http.StatusBadRequest},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodPost, tc.path, bytes.NewBufferString(tc.body))
			w := httptest.NewRecorder()
			hooksRunHandler(w, req)
			if w.Code != tc.code {
				t.Fatalf("got status %d, want %d (body=%s)", w.Code, tc.code, w.Body.String())
			}
		})
	}
}
