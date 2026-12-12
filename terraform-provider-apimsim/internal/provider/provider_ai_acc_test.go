package provider

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"slices"
	"strings"
	"sync"
	"testing"

	"github.com/hashicorp/terraform-plugin-testing/config"
	"github.com/hashicorp/terraform-plugin-testing/helper/acctest"
	"github.com/hashicorp/terraform-plugin-testing/helper/resource"
	"github.com/hashicorp/terraform-plugin-testing/terraform"

	"github.com/nickromney/apim-simulator/terraform-provider-apimsim/internal/client"
)

// These tests cover the AI-oriented surface: backends with credentials,
// managed identity and pools, policies at every scope, and a project that
// adds and removes backends by changing a variable. They assert against the
// management API itself, not only Terraform state.

var simulatorClient = sync.OnceValue(func() *client.Client {
	return client.New(os.Getenv("APIMSIM_ENDPOINT"), testCredentials(), nil)
})

func simulator() *client.Client { return simulatorClient() }

func testCredentials() client.Credentials {
	return client.Credentials{
		ClientID:     os.Getenv("APIMSIM_CLIENT_ID"),
		ClientSecret: os.Getenv("APIMSIM_CLIENT_SECRET"),
		Token:        os.Getenv("APIMSIM_TOKEN"),
	}
}

// testBearerToken returns a token for raw requests that bypass the client.
func testBearerToken() (string, error) {
	creds := testCredentials()
	if creds.ClientID == "" {
		return creds.Token, nil
	}
	resp, err := http.PostForm(strings.TrimRight(os.Getenv("APIMSIM_ENDPOINT"), "/")+client.TokenPath, url.Values{
		"grant_type":    {"client_credentials"},
		"client_id":     {creds.ClientID},
		"client_secret": {creds.ClientSecret},
	})
	if err != nil {
		return "", err
	}
	defer resp.Body.Close()
	var body struct {
		AccessToken string `json:"access_token"`
	}
	if resp.StatusCode != http.StatusOK || json.NewDecoder(resp.Body).Decode(&body) != nil || body.AccessToken == "" {
		return "", fmt.Errorf("token request failed: HTTP %d", resp.StatusCode)
	}
	return body.AccessToken, nil
}

// backendIDs lists the backend IDs on the simulator that start with prefix.
func backendIDs(prefix string) ([]string, error) {
	req, err := http.NewRequestWithContext(context.Background(), http.MethodGet,
		strings.TrimRight(os.Getenv("APIMSIM_ENDPOINT"), "/")+"/apim/management/backends", nil)
	if err != nil {
		return nil, err
	}
	token, err := testBearerToken()
	if err != nil {
		return nil, err
	}
	if token != "" {
		req.Header.Set("Authorization", "Bearer "+token)
	}
	resp, err := http.DefaultClient.Do(req)
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	var all []struct {
		ID string `json:"id"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&all); err != nil {
		return nil, err
	}
	ids := []string{}
	for _, b := range all {
		if strings.HasPrefix(b.ID, prefix) {
			ids = append(ids, b.ID)
		}
	}
	slices.Sort(ids)
	return ids, nil
}

// checkBackendIDs asserts the simulator holds exactly these backends under prefix.
func checkBackendIDs(prefix string, want ...string) resource.TestCheckFunc {
	return func(*terraform.State) error {
		got, err := backendIDs(prefix)
		if err != nil {
			return err
		}
		want = append([]string{}, want...)
		slices.Sort(want)
		if !slices.Equal(got, want) {
			return fmt.Errorf("simulator backends with prefix %q = %v, want %v", prefix, got, want)
		}
		return nil
	}
}

// checkStored reads a resource through the management API and hands it to fn.
func checkStored(path string, fn func(client.Object) error) resource.TestCheckFunc {
	return func(*terraform.State) error {
		stored, err := simulator().Get(context.Background(), path)
		if err != nil {
			return err
		}
		return fn(stored)
	}
}

func checkBackendGone(id string) resource.TestCheckFunc {
	return func(*terraform.State) error {
		if _, err := simulator().Get(context.Background(), "backends/"+id); err == nil {
			return fmt.Errorf("backend %s still exists", id)
		}
		return nil
	}
}

func credentialKeys(stored client.Object, field string) []string {
	keys := []string{}
	m, _ := stored[field].(map[string]any)
	for k := range m {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	return keys
}

func TestAccBackendHeaderCredentials(t *testing.T) {
	suffix := acctest.RandStringFromCharSet(6, acctest.CharSetAlphaNum)
	id := "cs-" + suffix
	cfg := func(headers, extra string) string {
		return fmt.Sprintf(`
resource "apimsim_backend" "content_safety" {
  backend_id  = %[1]q
  url         = "http://content-safety.example"
  description = "Content safety"
  header_credentials = {
%[2]s
  }
  %[3]s
}
`, id, headers, extra)
	}
	const oneHeader = `    "x-api-key" = "key-one"`
	const twoHeaders = `    "x-api-key" = "key-two"
    "x-tenant"  = "tenant-a"`
	const extras = `query_credentials = { "api-version" = "2024-09-01" }
  authorization_scheme    = "Bearer"
  authorization_parameter = "token-one"`

	resource.Test(t, resource.TestCase{
		ProtoV6ProviderFactories: factories,
		CheckDestroy:             checkBackendGone(id),
		Steps: []resource.TestStep{
			{
				Config: cfg(oneHeader, extras),
				Check: resource.ComposeAggregateTestCheckFunc(
					resource.TestCheckResourceAttr("apimsim_backend.content_safety", "header_credentials.x-api-key", "key-one"),
					resource.TestCheckResourceAttr("apimsim_backend.content_safety", "query_credentials.api-version", "2024-09-01"),
					resource.TestCheckResourceAttr("apimsim_backend.content_safety", "authorization_scheme", "Bearer"),
					resource.TestCheckResourceAttr("apimsim_backend.content_safety", "authorization_parameter", "token-one"),
					checkStored("backends/"+id, func(s client.Object) error {
						if got := credentialKeys(s, "header_credentials"); !slices.Equal(got, []string{"x-api-key"}) {
							return fmt.Errorf("header_credentials keys = %v", got)
						}
						if s["authorization_parameter"] != client.Mask {
							return fmt.Errorf("authorization_parameter = %v, want the mask", s["authorization_parameter"])
						}
						return nil
					}),
				),
			},
			{
				// An in-place update: new value, new key, no replacement.
				Config: cfg(twoHeaders, extras),
				Check: resource.ComposeAggregateTestCheckFunc(
					resource.TestCheckResourceAttr("apimsim_backend.content_safety", "header_credentials.x-api-key", "key-two"),
					resource.TestCheckResourceAttr("apimsim_backend.content_safety", "header_credentials.x-tenant", "tenant-a"),
					checkStored("backends/"+id, func(s client.Object) error {
						if got := credentialKeys(s, "header_credentials"); !slices.Equal(got, []string{"x-api-key", "x-tenant"}) {
							return fmt.Errorf("header_credentials keys = %v", got)
						}
						return nil
					}),
				),
			},
			{
				// Removing the credentials and the authorization clears them.
				Config: cfg("", ""),
				Check: checkStored("backends/"+id, func(s client.Object) error {
					if got := credentialKeys(s, "header_credentials"); len(got) != 0 {
						return fmt.Errorf("header_credentials keys = %v, want none", got)
					}
					if got := credentialKeys(s, "query_credentials"); len(got) != 0 {
						return fmt.Errorf("query_credentials keys = %v, want none", got)
					}
					if s["authorization_parameter"] != nil {
						return fmt.Errorf("authorization_parameter = %v, want null", s["authorization_parameter"])
					}
					return nil
				}),
			},
			{Config: cfg(twoHeaders, extras)},
			importStep("apimsim_backend.content_safety", "header_credentials", "query_credentials", "authorization_parameter"),
		},
	})
}

func TestAccBackendManagedIdentity(t *testing.T) {
	suffix := acctest.RandStringFromCharSet(6, acctest.CharSetAlphaNum)
	id := "mi-" + suffix
	cfg := fmt.Sprintf(`
resource "apimsim_backend" "foundry" {
  backend_id                = %[1]q
  url                       = "http://foundry.example"
  auth_type                 = "managed_identity"
  managed_identity_resource = "https://cognitiveservices.azure.com"
}
`, id)

	resource.Test(t, resource.TestCase{
		ProtoV6ProviderFactories: factories,
		CheckDestroy:             checkBackendGone(id),
		Steps: []resource.TestStep{
			{
				Config: cfg,
				Check: checkStored("backends/"+id, func(s client.Object) error {
					if s["managed_identity_resource"] != "https://cognitiveservices.azure.com" || s["auth_type"] != "managed_identity" {
						return fmt.Errorf("stored = %v", s)
					}
					return nil
				}),
			},
			importStep("apimsim_backend.foundry"),
		},
	})
}

func TestAccBackendPool(t *testing.T) {
	suffix := acctest.RandStringFromCharSet(6, acctest.CharSetAlphaNum)
	id := "pool-" + suffix
	cfg := func(weightB int) string {
		return fmt.Sprintf(`
resource "apimsim_backend" "a" {
  backend_id = "pool-a-%[1]s"
  url        = "http://a.example"
  # Azure refuses a circuit breaker on a pool; it belongs on a member.
  circuit_breaker = {
    failure_count         = 2
    interval_seconds      = 30
    trip_duration_seconds = 10
    error_statuses        = [429, 503]
  }
}

resource "apimsim_backend" "b" {
  backend_id = "pool-b-%[1]s"
  url        = "http://b.example"
}

resource "apimsim_backend" "pool" {
  backend_id = %[2]q
  type       = "pool"
  pool = [
    { backend_id = apimsim_backend.a.backend_id, priority = 1, weight = 3 },
    { backend_id = apimsim_backend.b.backend_id, priority = 2, weight = %[3]d },
  ]
}
`, suffix, id, weightB)
	}

	resource.Test(t, resource.TestCase{
		ProtoV6ProviderFactories: factories,
		CheckDestroy:             checkBackendGone(id),
		Steps: []resource.TestStep{
			{
				Config: cfg(1),
				Check: resource.ComposeAggregateTestCheckFunc(
					resource.TestCheckResourceAttr("apimsim_backend.pool", "pool.#", "2"),
					resource.TestCheckResourceAttr("apimsim_backend.a", "circuit_breaker.failure_count", "2"),
					checkStored("backends/"+id, func(s client.Object) error {
						members, _ := s["pool"].([]any)
						if len(members) != 2 {
							return fmt.Errorf("pool = %v", s["pool"])
						}
						return nil
					}),
				),
			},
			{Config: cfg(5), Check: resource.TestCheckResourceAttr("apimsim_backend.pool", "pool.1.weight", "5")},
			importStep("apimsim_backend.pool"),
		},
	})
}

func scopedPolicyXML(value string) string {
	return fmt.Sprintf(`<policies><inbound><base /><set-header name="x-scope" exists-action="override"><value>%s</value></set-header></inbound><backend><base /></backend><outbound><base /></outbound><on-error><base /></on-error></policies>`, value)
}

func TestAccPolicyScopes(t *testing.T) {
	suffix := acctest.RandStringFromCharSet(6, acctest.CharSetAlphaNum)
	cfg := func(value string) string {
		return fmt.Sprintf(`
resource "apimsim_product" "p" {
  product_id = "pol-%[1]s"
  name       = "Policy product"
}

resource "apimsim_api" "a" {
  api_id            = "pol-%[1]s"
  name              = "Policy API"
  path              = "pol-%[1]s"
  upstream_base_url = "http://backend.example"
}

resource "apimsim_api_operation" "o" {
  api_id       = apimsim_api.a.api_id
  operation_id = "list"
  name         = "List"
  url_template = "/items"
}

resource "apimsim_policy" "gateway" {
  scope_type = "gateway"
  scope_name = "global"
  xml        = %[2]q
}

resource "apimsim_policy" "product" {
  scope_type = "product"
  scope_name = apimsim_product.p.product_id
  xml        = %[2]q
}

resource "apimsim_policy" "operation" {
  scope_type = "operation"
  scope_name = "${apimsim_api.a.api_id}:${apimsim_api_operation.o.operation_id}"
  xml        = %[2]q
}
`, suffix, scopedPolicyXML(value))
	}
	stored := func(path, value string) resource.TestCheckFunc {
		return checkStored(path, func(s client.Object) error {
			if returned, _ := s["xml"].(string); withoutLayout(returned) != withoutLayout(scopedPolicyXML(value)) {
				return fmt.Errorf("%s xml = %v", path, s["xml"])
			}
			return nil
		})
	}
	// After destroy the gateway reads as the built-in default again.
	notStored := func(path, value string) resource.TestCheckFunc {
		return checkStored(path, func(s client.Object) error {
			if returned, _ := s["xml"].(string); withoutLayout(returned) == withoutLayout(scopedPolicyXML(value)) {
				return fmt.Errorf("%s still holds the destroyed policy", path)
			}
			return nil
		})
	}

	resource.Test(t, resource.TestCase{
		ProtoV6ProviderFactories: factories,
		CheckDestroy: func(s *terraform.State) error {
			// The product and its policy go together; the gateway policy must
			// have been removed by its own destroy.
			return notStored("policies/gateway/global", "two")(s)
		},
		Steps: []resource.TestStep{
			{
				Config: cfg("one"),
				Check: resource.ComposeAggregateTestCheckFunc(
					resource.TestCheckResourceAttr("apimsim_policy.gateway", "id", "gateway/global"),
					resource.TestCheckResourceAttr("apimsim_policy.operation", "id", "operation/pol-"+suffix+":list"),
					stored("policies/gateway/global", "one"),
					stored("policies/product/pol-"+suffix, "one"),
					stored("policies/operation/pol-"+suffix+":list", "one"),
				),
			},
			{
				Config: cfg("two"),
				Check: resource.ComposeAggregateTestCheckFunc(
					stored("policies/gateway/global", "two"),
					stored("policies/product/pol-"+suffix, "two"),
					stored("policies/operation/pol-"+suffix+":list", "two"),
				),
			},
			importStep("apimsim_policy.gateway", "xml"),   // imported in the server's layout
			importStep("apimsim_policy.product", "xml"),   // imported in the server's layout
			importStep("apimsim_policy.operation", "xml"), // imported in the server's layout
			{
				// Destroying the policy resources alone empties product and
				// operation scope and puts the gateway back to its default.
				Config: strings.SplitN(cfg("two"), `resource "apimsim_policy" "gateway"`, 2)[0],
				Check: resource.ComposeAggregateTestCheckFunc(
					notStored("policies/gateway/global", "two"),
					notStored("policies/product/pol-"+suffix, "two"),
					notStored("policies/operation/pol-"+suffix+":list", "two"),
				),
			},
		},
	})
}

// TestAccBackendsFollowAVariable: a project declares zero, one or many
// backends by changing a variable. Each step must apply cleanly (the harness
// re-plans and demands an empty plan) and leave exactly the declared backends
// on the simulator. The plugin-testing harness cannot read for_each state, so
// the models use count; for_each behaves the same under a real terraform.
func TestAccBackendsFollowAVariable(t *testing.T) {
	suffix := acctest.RandStringFromCharSet(6, acctest.CharSetAlphaNum)
	prefix := "var-" + suffix + "-"
	cfg := `
variable "suffix" { type = string }

variable "content_safety" {
  type = object({ url = string, key = string })
  default = null
}

variable "models" {
  type    = list(string)
  default = []
}

resource "apimsim_backend" "content_safety" {
  count      = var.content_safety == null ? 0 : 1
  backend_id = "var-${var.suffix}-content-safety"
  url        = var.content_safety.url
  header_credentials = {
    "ocp-apim-subscription-key" = var.content_safety.key
  }
}

resource "apimsim_backend" "model" {
  count      = length(var.models)
  backend_id = "var-${var.suffix}-${var.models[count.index]}"
  url        = "http://${var.models[count.index]}.example"
}
`
	safety := config.ObjectVariable(map[string]config.Variable{
		"url": config.StringVariable("http://cs.example"),
		"key": config.StringVariable("k"),
	})
	step := func(withSafety bool, models []string, want ...string) resource.TestStep {
		ms := make([]config.Variable, len(models))
		for i, m := range models {
			ms[i] = config.StringVariable(m)
		}
		vars := config.Variables{
			"suffix": config.StringVariable(suffix),
			"models": config.ListVariable(ms...),
		}
		if withSafety { // left out, content_safety keeps its null default
			vars["content_safety"] = safety
		}
		return resource.TestStep{Config: cfg, ConfigVariables: vars, Check: checkBackendIDs(prefix, want...)}
	}

	resource.Test(t, resource.TestCase{
		ProtoV6ProviderFactories: factories,
		CheckDestroy:             checkBackendIDs(prefix),
		Steps: []resource.TestStep{
			step(false, nil),
			step(true, nil, prefix+"content-safety"),
			step(true, []string{"gpt4o", "phi"}, prefix+"content-safety", prefix+"gpt4o", prefix+"phi"),
			step(true, []string{"gpt4o"}, prefix+"content-safety", prefix+"gpt4o"),
			step(false, nil),
		},
	})
}
