// Package client talks to the simulator's management API (/apim/management).
//
// It knows nothing about Terraform: it sends and receives JSON objects and
// turns HTTP failures into errors a caller can branch on.
package client

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"time"
)

// ErrNotFound reports a 404: the resource does not exist (any more).
var ErrNotFound = errors.New("not found")

// Object is one JSON object, as the management API sends and receives it.
// Numbers decode as json.Number so integers survive the round trip exactly.
type Object = map[string]any

// Mask is what the simulator returns in place of a secret.
const Mask = "***"

// IsMasked reports whether a value the server returned stands in for a secret
// it will not reveal. A client must keep its own copy of such a value.
func IsMasked(value any) bool {
	return value == Mask
}

// APIError is a non-2xx, non-404 response.
type APIError struct {
	Method string
	Path   string
	Status int
	Detail string
}

func (e *APIError) Error() string {
	return fmt.Sprintf("%s %s: HTTP %d: %s", e.Method, e.Path, e.Status, e.Detail)
}

// TokenPath is the simulator's stand-in for Entra ID's token endpoint.
const TokenPath = "/apim/oauth2/v2.0/token"

// renewMargin is how long before expiry a cached token is replaced.
const renewMargin = 30 * time.Second

// ErrTokenEndpointNotFound reports a 404 from the token endpoint. It is not
// ErrNotFound: callers treat that as "resource deleted", but here the
// simulator has no local clients configured (or the endpoint is wrong).
var ErrTokenEndpointNotFound = errors.New("token endpoint not found")

// Credentials say how to sign in to the management API. Set either ClientID
// and ClientSecret (the client fetches and renews tokens itself) or Token (an
// already issued bearer token), not both. All empty sends no Authorization
// header, which only works against a simulator without management sign-in.
type Credentials struct {
	ClientID     string
	ClientSecret string
	Token        string
}

// Validate reports an unusable combination of credentials.
func (c Credentials) Validate() error {
	switch {
	case (c.ClientID == "") != (c.ClientSecret == ""):
		return errors.New("client_id and client_secret must be set together")
	case c.Token != "" && c.ClientID != "":
		return errors.New("set either token or client_id and client_secret, not both")
	}
	return nil
}

// Client is safe for concurrent use.
type Client struct {
	endpoint string
	base     string
	creds    Credentials
	http     *http.Client

	mu      sync.Mutex
	token   string
	expires time.Time // zero for a token supplied by the caller
}

// New returns a client for the simulator at endpoint (for example
// http://localhost:8000). It never follows a redirect to another host, so a
// credential cannot be sent anywhere but the endpoint.
func New(endpoint string, creds Credentials, httpClient *http.Client) *Client {
	if httpClient == nil {
		httpClient = http.DefaultClient
	}
	guarded := *httpClient
	guarded.CheckRedirect = refuseOtherHost
	endpoint = strings.TrimRight(endpoint, "/")
	return &Client{
		endpoint: endpoint,
		base:     endpoint + "/apim/management/",
		creds:    creds,
		http:     &guarded,
		token:    creds.Token,
	}
}

func refuseOtherHost(req *http.Request, via []*http.Request) error {
	first := via[0].URL
	if req.URL.Host != first.Host || req.URL.Scheme != first.Scheme {
		return fmt.Errorf("refusing redirect from %s://%s to %s://%s: credentials are only sent to the configured endpoint",
			first.Scheme, first.Host, req.URL.Scheme, req.URL.Host)
	}
	if len(via) >= 10 {
		return errors.New("stopped after 10 redirects")
	}
	return nil
}

// redact removes the client secret and tokens from text bound for an error.
func (c *Client) redact(text string) string {
	for _, secret := range []string{c.creds.ClientSecret, c.creds.Token, c.currentToken()} {
		if secret != "" {
			text = strings.ReplaceAll(text, secret, Mask)
		}
	}
	return text
}

func (c *Client) currentToken() string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.token
}

// bearer returns a token to send, fetching one when none is cached or the
// cached one is about to expire. It returns "" when no credentials are set.
func (c *Client) bearer(ctx context.Context) (string, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.token != "" && (c.expires.IsZero() || time.Now().Before(c.expires.Add(-renewMargin))) {
		return c.token, nil
	}
	if c.creds.ClientID == "" {
		return c.token, nil // a caller-supplied token cannot be renewed
	}
	return c.fetchLocked(ctx)
}

// renew replaces rejected, after a 401. It reports false when there is
// nothing to renew with, or another goroutine already replaced the token.
func (c *Client) renew(ctx context.Context, rejected string) (string, bool, error) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.creds.ClientID == "" {
		return "", false, nil
	}
	if c.token != rejected && c.token != "" {
		return c.token, true, nil
	}
	token, err := c.fetchLocked(ctx)
	return token, err == nil, err
}

func (c *Client) fetchLocked(ctx context.Context) (string, error) {
	form := url.Values{
		"grant_type":    {"client_credentials"},
		"client_id":     {c.creds.ClientID},
		"client_secret": {c.creds.ClientSecret},
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, c.endpoint+TokenPath, strings.NewReader(form.Encode()))
	if err != nil {
		return "", err
	}
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	req.Header.Set("Accept", "application/json")

	resp, err := c.http.Do(req)
	if err != nil {
		return "", fmt.Errorf("fetch token: %s", c.redactLocked(err.Error()))
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 1<<20))
	if err != nil {
		return "", fmt.Errorf("read token response: %w", err)
	}

	switch {
	case resp.StatusCode == http.StatusNotFound:
		return "", fmt.Errorf("POST %s: %w: the simulator has no local clients (set control_plane.local_clients in its config) or the endpoint is wrong",
			TokenPath, ErrTokenEndpointNotFound)
	case resp.StatusCode != http.StatusOK:
		return "", fmt.Errorf("POST %s: HTTP %d: %s", TokenPath, resp.StatusCode, c.redactLocked(tokenError(raw)))
	}
	var body struct {
		AccessToken string `json:"access_token"`
		ExpiresIn   int64  `json:"expires_in"`
	}
	if err := json.Unmarshal(raw, &body); err != nil || body.AccessToken == "" {
		return "", fmt.Errorf("POST %s: the response has no access_token", TokenPath)
	}
	c.token = body.AccessToken
	c.expires = time.Now().Add(time.Duration(body.ExpiresIn) * time.Second)
	return c.token, nil
}

// redactLocked is redact for callers already holding c.mu.
func (c *Client) redactLocked(text string) string {
	for _, secret := range []string{c.creds.ClientSecret, c.creds.Token, c.token} {
		if secret != "" {
			text = strings.ReplaceAll(text, secret, Mask)
		}
	}
	return text
}

func tokenError(raw []byte) string {
	var body struct {
		Error       string `json:"error"`
		Description string `json:"error_description"`
	}
	if json.Unmarshal(raw, &body) == nil && (body.Error != "" || body.Description != "") {
		return strings.TrimSpace(body.Error + ": " + body.Description)
	}
	return strings.TrimSpace(string(raw))
}

// Get reads the resource at path, relative to /apim/management/.
func (c *Client) Get(ctx context.Context, path string) (Object, error) {
	return c.do(ctx, http.MethodGet, path, nil)
}

// Put creates or replaces the resource at path and returns what was stored.
func (c *Client) Put(ctx context.Context, path string, body Object) (Object, error) {
	if body == nil {
		body = Object{}
	}
	return c.do(ctx, http.MethodPut, path, body)
}

// Delete removes the resource at path.
func (c *Client) Delete(ctx context.Context, path string) error {
	_, err := c.do(ctx, http.MethodDelete, path, nil)
	return err
}

func (c *Client) do(ctx context.Context, method, path string, body Object) (Object, error) {
	var encoded []byte
	if body != nil {
		var err error
		if encoded, err = json.Marshal(body); err != nil {
			return nil, fmt.Errorf("encode %s %s: %w", method, path, err)
		}
	}

	token, err := c.bearer(ctx)
	if err != nil {
		return nil, err
	}
	status, raw, err := c.send(ctx, method, path, encoded, token)
	if err != nil {
		return nil, err
	}
	if status == http.StatusUnauthorized {
		// Renew once and retry once: the token may have expired early or the
		// simulator may have restarted (tokens do not survive that).
		fresh, ok, renewErr := c.renew(ctx, token)
		if renewErr != nil {
			return nil, renewErr
		}
		if ok {
			if status, raw, err = c.send(ctx, method, path, encoded, fresh); err != nil {
				return nil, err
			}
		}
	}

	switch {
	case status == http.StatusNotFound:
		return nil, fmt.Errorf("%s %s: %w", method, path, ErrNotFound)
	case status >= 300:
		return nil, &APIError{Method: method, Path: path, Status: status, Detail: c.redact(detail(raw))}
	case len(bytes.TrimSpace(raw)) == 0:
		return Object{}, nil
	}

	decoder := json.NewDecoder(bytes.NewReader(raw))
	decoder.UseNumber()
	var out Object
	if err := decoder.Decode(&out); err != nil {
		return nil, fmt.Errorf("decode %s %s: %w", method, path, err)
	}
	return out, nil
}

// send makes one attempt. The body is re-sent from bytes, so a retry is safe.
func (c *Client) send(ctx context.Context, method, path string, body []byte, token string) (int, []byte, error) {
	var payload io.Reader
	if body != nil {
		payload = bytes.NewReader(body)
	}
	req, err := http.NewRequestWithContext(ctx, method, c.base+path, payload)
	if err != nil {
		return 0, nil, err
	}
	req.Header.Set("Accept", "application/json")
	if body != nil {
		req.Header.Set("Content-Type", "application/json")
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}

	resp, err := c.http.Do(req)
	if err != nil {
		return 0, nil, fmt.Errorf("%s %s: %s", method, path, c.redact(err.Error()))
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(io.LimitReader(resp.Body, 16<<20))
	if err != nil {
		return 0, nil, fmt.Errorf("read %s %s: %w", method, path, err)
	}
	return resp.StatusCode, raw, nil
}

// detail pulls the human-readable message out of an error body. FastAPI uses
// "detail" (a string, or a list of validation errors); the gateway's own
// errors use "message".
func detail(raw []byte) string {
	var body struct {
		Detail  any    `json:"detail"`
		Message string `json:"message"`
	}
	if json.Unmarshal(raw, &body) == nil {
		switch d := body.Detail.(type) {
		case string:
			return d
		case nil:
		default:
			if encoded, err := json.Marshal(d); err == nil {
				return string(encoded)
			}
		}
		if body.Message != "" {
			return body.Message
		}
	}
	return strings.TrimSpace(string(raw))
}
