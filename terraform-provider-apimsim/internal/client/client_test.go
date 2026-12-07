package client

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
)

func TestPutSendsBearerTokenAndDecodesNumbersExactly(t *testing.T) {
	var gotAuth, gotPath string
	var gotBody Object
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotAuth, gotPath = r.Header.Get("Authorization"), r.URL.EscapedPath()
		raw, _ := io.ReadAll(r.Body)
		_ = json.Unmarshal(raw, &gotBody)
		_, _ = w.Write([]byte(`{"subscriptions_limit": 9007199254740993}`))
	}))
	defer server.Close()

	out, err := New(server.URL+"/", Credentials{Token: "tok"}, nil).Put(context.Background(), "products/p%201", Object{"name": "P"})
	if err != nil {
		t.Fatal(err)
	}

	if gotAuth != "Bearer tok" || gotPath != "/apim/management/products/p%201" || gotBody["name"] != "P" {
		t.Fatalf("request = auth %q path %q body %v", gotAuth, gotPath, gotBody)
	}
	if out["subscriptions_limit"] != json.Number("9007199254740993") {
		t.Fatalf("number lost precision: %#v", out["subscriptions_limit"])
	}
}

func TestErrorsAreClassified(t *testing.T) {
	cases := map[string]struct {
		status int
		body   string
		check  func(error) bool
	}{
		"404 is ErrNotFound": {404, `{"detail":"Product not found"}`, func(err error) bool { return errors.Is(err, ErrNotFound) }},
		"422 keeps validation detail": {422, `{"detail":[{"msg":"Field required"}]}`, func(err error) bool {
			var apiErr *APIError
			return errors.As(err, &apiErr) && apiErr.Status == 422 && apiErr.Detail == `[{"msg":"Field required"}]`
		}},
		"gateway message is used": {409, `{"statusCode":409,"message":"Conflict"}`, func(err error) bool {
			var apiErr *APIError
			return errors.As(err, &apiErr) && apiErr.Detail == "Conflict"
		}},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
				w.WriteHeader(tc.status)
				_, _ = w.Write([]byte(tc.body))
			}))
			defer server.Close()

			_, err := New(server.URL, Credentials{}, nil).Get(context.Background(), "products/p1")

			if err == nil || !tc.check(err) {
				t.Fatalf("unexpected error: %v", err)
			}
		})
	}
}

func TestIsMasked(t *testing.T) {
	for value, want := range map[any]bool{"***": true, "[redacted]": false, "secret": false, nil: false, 3: false} {
		if IsMasked(value) != want {
			t.Errorf("IsMasked(%#v) = %v", value, !want)
		}
	}
}

// fakeSimulator issues tokens "tok-1", "tok-2", ... and accepts only the
// newest one on the management path.
type fakeSimulator struct {
	issued    atomic.Int32
	expiresIn int
	mu        sync.Mutex
	valid     string
	forms     []url.Values
	bodies    []string
}

func (f *fakeSimulator) handler() http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == TokenPath {
			_ = r.ParseForm()
			f.mu.Lock()
			f.forms = append(f.forms, r.PostForm)
			f.mu.Unlock()
			if r.PostForm.Get("client_secret") != "s3cret" {
				w.WriteHeader(401)
				_, _ = w.Write([]byte(`{"error":"invalid_client","error_description":"The client ID or secret is wrong, you sent ` + r.PostForm.Get("client_secret") + `"}`))
				return
			}
			n := f.issued.Add(1)
			f.mu.Lock()
			f.valid = "tok-" + strconv.Itoa(int(n))
			token := f.valid
			f.mu.Unlock()
			_, _ = w.Write([]byte(`{"token_type":"Bearer","expires_in":` + itoa(f.expiresIn) + `,"access_token":"` + token + `"}`))
			return
		}
		raw, _ := io.ReadAll(r.Body)
		f.mu.Lock()
		f.bodies = append(f.bodies, string(raw))
		ok := r.Header.Get("Authorization") == "Bearer "+f.valid
		f.mu.Unlock()
		if !ok {
			w.WriteHeader(401)
			_, _ = w.Write([]byte(`{"detail":"bad token"}`))
			return
		}
		_, _ = w.Write([]byte(`{"ok":true}`))
	})
}

func itoa(n int) string { return strconv.Itoa(n) }

func TestTokenIsFetchedLazilyAndCached(t *testing.T) {
	sim := &fakeSimulator{expiresIn: 3600}
	server := httptest.NewServer(sim.handler())
	defer server.Close()
	c := New(server.URL, Credentials{ClientID: "tf", ClientSecret: "s3cret"}, nil)

	if sim.issued.Load() != 0 {
		t.Fatal("token fetched before first use")
	}
	for range 3 {
		if _, err := c.Get(context.Background(), "products/p"); err != nil {
			t.Fatal(err)
		}
	}

	if sim.issued.Load() != 1 {
		t.Fatalf("issued %d tokens, want 1", sim.issued.Load())
	}
	form := sim.forms[0]
	if form.Get("grant_type") != "client_credentials" || form.Get("client_id") != "tf" {
		t.Fatalf("token form = %v", form)
	}
}

func TestTokenIsRenewedBeforeExpiry(t *testing.T) {
	sim := &fakeSimulator{expiresIn: 10} // inside the renewal margin at once
	server := httptest.NewServer(sim.handler())
	defer server.Close()
	c := New(server.URL, Credentials{ClientID: "tf", ClientSecret: "s3cret"}, nil)

	for range 2 {
		if _, err := c.Get(context.Background(), "x"); err != nil {
			t.Fatal(err)
		}
	}

	if sim.issued.Load() != 2 {
		t.Fatalf("issued %d tokens, want 2", sim.issued.Load())
	}
}

func TestUnauthorizedRenewsOnceAndResendsTheBody(t *testing.T) {
	sim := &fakeSimulator{expiresIn: 3600}
	server := httptest.NewServer(sim.handler())
	defer server.Close()
	c := New(server.URL, Credentials{ClientID: "tf", ClientSecret: "s3cret"}, nil)
	if _, err := c.Get(context.Background(), "x"); err != nil {
		t.Fatal(err)
	}
	sim.mu.Lock()
	sim.valid = "restarted" // the simulator forgot every token
	sim.bodies = nil
	sim.mu.Unlock()

	_, err := c.Put(context.Background(), "products/p", Object{"name": "P"})

	if err != nil {
		t.Fatal(err)
	}
	if sim.issued.Load() != 2 {
		t.Fatalf("issued %d tokens, want 2", sim.issued.Load())
	}
	if len(sim.bodies) != 2 || sim.bodies[0] != sim.bodies[1] || sim.bodies[1] != `{"name":"P"}` {
		t.Fatalf("bodies = %q", sim.bodies)
	}
}

func TestUnauthorizedAfterRetryIsAnAPIError(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path == TokenPath {
			_, _ = w.Write([]byte(`{"access_token":"t","expires_in":3600}`))
			return
		}
		w.WriteHeader(401)
		_, _ = w.Write([]byte(`{"detail":"nope"}`))
	}))
	defer server.Close()

	_, err := New(server.URL, Credentials{ClientID: "tf", ClientSecret: "s3cret"}, nil).Get(context.Background(), "x")

	var apiErr *APIError
	if !errors.As(err, &apiErr) || apiErr.Status != 401 {
		t.Fatalf("err = %v", err)
	}
}

func TestSuppliedTokenIsNotRenewed(t *testing.T) {
	var calls atomic.Int32
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		calls.Add(1)
		w.WriteHeader(401)
		_, _ = w.Write([]byte(`{"detail":"expired"}`))
	}))
	defer server.Close()

	_, err := New(server.URL, Credentials{Token: "old"}, nil).Get(context.Background(), "x")

	var apiErr *APIError
	if !errors.As(err, &apiErr) || apiErr.Status != 401 || calls.Load() != 1 {
		t.Fatalf("err = %v, calls = %d", err, calls.Load())
	}
}

func TestTokenEndpoint404IsNotAMissingResource(t *testing.T) {
	server := httptest.NewServer(http.NotFoundHandler())
	defer server.Close()

	_, err := New(server.URL, Credentials{ClientID: "tf", ClientSecret: "s3cret"}, nil).Get(context.Background(), "products/p")

	if !errors.Is(err, ErrTokenEndpointNotFound) || errors.Is(err, ErrNotFound) {
		t.Fatalf("err = %v", err)
	}
}

func TestTokenEndpoint401NeverEchoesTheSecret(t *testing.T) {
	sim := &fakeSimulator{expiresIn: 3600}
	server := httptest.NewServer(sim.handler())
	defer server.Close()
	// The fake echoes the secret it was sent into error_description.
	c := New(server.URL, Credentials{ClientID: "tf", ClientSecret: "wrong-secret"}, nil)

	_, err := c.Get(context.Background(), "x")

	if err == nil || !strings.Contains(err.Error(), "invalid_client") {
		t.Fatalf("err = %v", err)
	}
	if strings.Contains(err.Error(), "wrong-secret") {
		t.Fatalf("secret leaked: %v", err)
	}
}

func TestManagementErrorsRedactTheToken(t *testing.T) {
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(400)
		_, _ = w.Write([]byte(`{"detail":"bad header ` + r.Header.Get("Authorization") + `"}`))
	}))
	defer server.Close()

	_, err := New(server.URL, Credentials{Token: "supersecrettoken"}, nil).Get(context.Background(), "x")

	if err == nil || strings.Contains(err.Error(), "supersecrettoken") {
		t.Fatalf("err = %v", err)
	}
}

func TestRedirectToAnotherHostIsRefused(t *testing.T) {
	var leaked atomic.Bool
	other := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		leaked.Store(true)
	}))
	defer other.Close()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, other.URL+"/steal", http.StatusTemporaryRedirect)
	}))
	defer server.Close()

	_, err := New(server.URL, Credentials{Token: "tok"}, nil).Get(context.Background(), "x")

	if err == nil || !strings.Contains(err.Error(), "refusing redirect") {
		t.Fatalf("err = %v", err)
	}
	if leaked.Load() {
		t.Fatal("the redirect target was contacted")
	}
}

func TestTokenRequestRedirectIsRefused(t *testing.T) {
	other := httptest.NewServer(http.HandlerFunc(func(http.ResponseWriter, *http.Request) {
		t.Error("redirect target was contacted")
	}))
	defer other.Close()
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, other.URL, http.StatusTemporaryRedirect)
	}))
	defer server.Close()

	_, err := New(server.URL, Credentials{ClientID: "tf", ClientSecret: "s3cret"}, nil).Get(context.Background(), "x")

	if err == nil || !strings.Contains(err.Error(), "refusing redirect") || strings.Contains(err.Error(), "s3cret") {
		t.Fatalf("err = %v", err)
	}
}

func TestConcurrentCallsShareOneToken(t *testing.T) {
	sim := &fakeSimulator{expiresIn: 3600}
	server := httptest.NewServer(sim.handler())
	defer server.Close()
	c := New(server.URL, Credentials{ClientID: "tf", ClientSecret: "s3cret"}, nil)

	var wg sync.WaitGroup
	for range 20 {
		wg.Add(1)
		go func() {
			defer wg.Done()
			if _, err := c.Get(context.Background(), "x"); err != nil {
				t.Error(err)
			}
		}()
	}
	wg.Wait()

	if sim.issued.Load() != 1 {
		t.Fatalf("issued %d tokens, want 1", sim.issued.Load())
	}
}

func TestCredentialsValidate(t *testing.T) {
	cases := map[string]struct {
		creds Credentials
		ok    bool
	}{
		"none":           {Credentials{}, true},
		"pair":           {Credentials{ClientID: "a", ClientSecret: "b"}, true},
		"token":          {Credentials{Token: "t"}, true},
		"id only":        {Credentials{ClientID: "a"}, false},
		"secret only":    {Credentials{ClientSecret: "b"}, false},
		"token and pair": {Credentials{ClientID: "a", ClientSecret: "b", Token: "t"}, false},
		"token and id":   {Credentials{ClientID: "a", Token: "t"}, false},
	}
	for name, tc := range cases {
		if err := tc.creds.Validate(); (err == nil) != tc.ok {
			t.Errorf("%s: err = %v", name, err)
		}
	}
}
