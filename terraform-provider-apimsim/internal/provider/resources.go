package provider

import (
	"maps"

	"github.com/hashicorp/terraform-plugin-framework/resource"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema"
	"github.com/hashicorp/terraform-plugin-framework/types"

	"github.com/nickromney/apim-simulator/terraform-provider-apimsim/internal/client"
)

// The resource catalogue. Each entry is a model (the fields and their roles,
// see codec.go) and a spec (URL, docs, schema for the body attributes). Names
// and defaults follow the management API's request models in
// app/management_api.py.
var resources = []func() resource.Resource{
	register[productModel](spec{
		name: "product",
		path: "products/{product_id}",
		doc:  "A product: a set of APIs that callers subscribe to. Destroying it also deletes its subscriptions.",
		// As azurerm does: subscriptions made outside Terraform would block the delete.
		deleteQuery: "?deleteSubscriptions=true",
		attributes: map[string]schema.Attribute{
			"name":                 required("Display name."),
			"description":          optional("Description shown in the developer portal."),
			"state":                defaulted("`published` or `not_published`.", "not_published"),
			"require_subscription": flag("Whether callers need a subscription key.", true),
			"approval_required":    flag("Whether an administrator approves new subscriptions.", false),
			"subscriptions_limit":  optionalInt("Maximum subscriptions per user."),
			"terms":                optional("Terms of use shown when subscribing."),
			"resource_id":          resourceID,
		},
	}),
	register[apiModel](spec{
		name: "api",
		path: "apis/{api_id}",
		doc:  "An API: a path on the gateway, forwarded to an upstream service.",
		attributes: map[string]schema.Attribute{
			"name":                      required("Display name."),
			"path":                      required("Gateway path the API is served under, without a leading slash."),
			"upstream_base_url":         required("Base URL requests are forwarded to."),
			"upstream_path_prefix":      defaulted("Prefix added to the upstream path.", ""),
			"protocols":                 defaultedList("Accepted protocols.", "http", "https"),
			"backend":                   optional("ID of an `apimsim_backend` to forward to instead of `upstream_base_url`."),
			"products":                  computedList("IDs of the products that include this API. Leave it out when `apimsim_product_api` manages the links; set it to `[]` to remove every link."),
			"api_version_set":           optional("ID of the version set this API belongs to."),
			"api_version":               optional("Version name within the version set."),
			"subscription_header_names": optionalList("Headers that carry the subscription key."),
			"gateways":                  defaultedList("Gateways that serve this API.", "managed"),
			"resource_id":               resourceID,
		},
	}),
	register[operationModel](spec{
		name: "api_operation",
		path: "apis/{api_id}/operations/{operation_id}",
		doc:  "An operation: one method and URL template within an API.",
		attributes: map[string]schema.Attribute{
			"name":         required("Display name."),
			"method":       defaulted("HTTP method.", "GET"),
			"url_template": required("URL template relative to the API path, such as `/items/{id}`."),
			"description":  optional("Description."),
			"resource_id":  resourceID,
		},
	}),
	register[apiPolicyModel](spec{
		name: "api_policy",
		path: "policies/api/{api_id}",
		doc:  "The policy document at API scope. Destroying it removes the policy, so the API only inherits.",
		attributes: map[string]schema.Attribute{
			"xml": required("Policy XML."),
		},
	}),
	register[policyModel](spec{
		name: "policy",
		path: "policies/{scope_type}/{scope_name}",
		doc: "The policy document at one scope: `gateway` (global, with `scope_name = \"global\"`), `product`, `operation` " +
			"(`scope_name = \"{api_id}:{operation_id}\"`), `api` or `workspace`. Destroying it removes the policy, so the scope " +
			"only inherits; at `gateway` scope the simulator then serves its built-in default policy.",
		attributes: map[string]schema.Attribute{
			"xml": required("Policy XML."),
		},
	}),
	register[productAPIModel](spec{
		name:       "product_api",
		path:       "products/{product_id}/apis/{api_id}",
		doc:        "Adds an API to a product. Use it instead of `products` on `apimsim_api`, not alongside it.",
		attributes: map[string]schema.Attribute{},
	}),
	register[subscriptionModel](spec{
		name: "subscription",
		path: "subscriptions/{subscription_id}",
		doc:  "A subscription: a pair of keys that grants access to its products, one API, or every API.",
		attributes: map[string]schema.Attribute{
			"name":           required("Display name."),
			"state":          defaulted("`active`, `suspended`, `cancelled`, `submitted`, `rejected` or `expired`.", "active"),
			"products":       defaultedList("IDs of the products the subscription grants. Set one scope: `products`, `api_id` or `all_apis`."),
			"api_id":         optional("ID of the one API the subscription grants."),
			"all_apis":       flag("Whether the subscription grants every API.", false),
			"service_scoped": flag("Whether this is the built-in all-access subscription.", false),
			"primary_key":    generatedSecret("Primary key. Generated when left out."),
			"secondary_key":  generatedSecret("Secondary key. Generated when left out."),
			"created_by":     computedString("Who created the subscription."),
			"resource_id":    resourceID,
		},
		decode: flattenSubscriptionKeys,
	}),
	register[apiVersionSetModel](spec{
		name: "api_version_set",
		path: "api-version-sets/{version_set_id}",
		doc:  "A version set: groups the versions of an API and says how callers pick one.",
		attributes: map[string]schema.Attribute{
			"display_name":        required("Display name."),
			"description":         optional("Description."),
			"versioning_scheme":   required("`Segment`, `Query` or `Header`."),
			"version_header_name": optional("Header that carries the version, for the `Header` scheme."),
			"version_query_name":  optional("Query parameter that carries the version, for the `Query` scheme."),
			"resource_id":         resourceID,
		},
	}),
	register[groupModel](spec{
		name: "group",
		path: "groups/{group_id}",
		doc:  "A group of users. Products grant access to groups.",
		attributes: map[string]schema.Attribute{
			"name":        required("Display name."),
			"description": optional("Description."),
			"external_id": optional("ID of the matching group in an external identity provider."),
			"type":        defaulted("`custom`, `system` or `external`.", "custom"),
			"resource_id": resourceID,
		},
	}),
	register[userModel](spec{
		name: "user",
		path: "users/{user_id}",
		doc:  "A developer portal user.",
		attributes: map[string]schema.Attribute{
			"email":        optional("Email address."),
			"first_name":   optional("First name."),
			"last_name":    optional("Last name."),
			"note":         optional("Administrator's note about the user."),
			"state":        optional("`active`, `blocked`, `pending` or `deleted`."),
			"confirmation": optional("`signup` or `invite`."),
			"name":         computedString("Full name, from the first and last names."),
			"resource_id":  resourceID,
		},
	}),
	register[loggerModel](spec{
		name: "logger",
		path: "loggers/{logger_id}",
		doc:  "A logger that diagnostics and the log-to-eventhub policy write to. Application Insights and Event Hubs settings are not managed yet.",
		attributes: map[string]schema.Attribute{
			"logger_type":        defaulted("`custom`, `applicationInsights`, `azureEventHub` or `azureMonitor`.", "custom"),
			"description":        optional("Description."),
			"buffered":           flag("Whether records are buffered before they are sent.", true),
			"target_resource_id": optional("Resource ID of what the logger writes to."),
			"resource_id":        resourceID,
		},
	}),
	register[diagnosticModel](spec{
		name: "diagnostic",
		path: "diagnostics/{diagnostic_id}",
		doc:  "A service-scope diagnostic, such as `applicationinsights`. Per-message settings (`frontend_request` and the like) are not managed yet.",
		attributes: map[string]schema.Attribute{
			"logger_id":                 optional("ID of the `apimsim_logger` to write to."),
			"always_log_errors":         optionalBool("Whether to log every failed request regardless of sampling."),
			"http_correlation_protocol": optional("`None`, `Legacy` or `W3C`."),
			"log_client_ip":             optionalBool("Whether to log the caller's IP address."),
			"sampling_percentage":       optionalFloat("Percentage of requests to log, from 0 to 100."),
			"verbosity":                 optional("`verbose`, `information` or `error`."),
			"operation_name_format":     optional("`Name` or `Url`."),
			"resource_id":               resourceID,
		},
	}),
	register[globalSchemaModel](spec{
		name: "global_schema",
		path: "schemas/{schema_id}",
		doc:  "A service-level schema that validate-content and validate-headers reference by `schema-id`.",
		attributes: map[string]schema.Attribute{
			"type":        defaulted("`json` or `xml`.", "json"),
			"value":       required("The schema document."),
			"description": optional("Description."),
			"resource_id": resourceID,
		},
	}),
	register[workspaceModel](spec{
		name: "workspace",
		path: "workspaces/{workspace_id}",
		doc:  "A workspace: a team's isolated set of APIs, products and other resources. Needs a service-wide contributor.",
		attributes: map[string]schema.Attribute{
			"display_name": required("Display name."),
			"description":  optional("Description."),
			"gateways":     computedList("Gateways that serve the workspace's APIs. The simulator uses the managed gateway when this is left out."),
			"resource_id":  resourceID,
		},
	}),
	register[workspaceGatewayModel](spec{
		name: "workspace_gateway",
		path: "workspace-gateways/{gateway_id}",
		doc:  "A gateway that workspaces can be assigned to.",
		attributes: map[string]schema.Attribute{
			"display_name": required("Display name."),
			"description":  optional("Description."),
			"host_names":   derivedList("Host names the gateway answers on. Left out, the simulator derives one."),
			"resource_id":  resourceID,
		},
	}),
	register[backendModel](spec{
		name: "backend",
		path: "backends/{backend_id}",
		doc:  "A backend: a named upstream that APIs and policies can forward to.",
		attributes: map[string]schema.Attribute{
			"url":                            defaulted("Base URL. Leave empty for a pool.", ""),
			"description":                    optional("Description."),
			"type":                           defaulted("`single` or `pool`.", "single"),
			"auth_type":                      defaulted("`none`, `basic`, `managed_identity`, ….", "none"),
			"basic_username":                 optional("User name for basic authentication."),
			"basic_password":                 secret("Password for basic authentication. The simulator never returns it."),
			"managed_identity_resource":      optional("Resource (audience) to request a managed-identity token for, such as `https://cognitiveservices.azure.com`. Used with `auth_type = \"managed_identity\"`."),
			"authorization_scheme":           optional("Scheme of the `Authorization` header sent to the backend, such as `Bearer`."),
			"authorization_parameter":        secret("Parameter of the `Authorization` header, such as a token. The simulator never returns it."),
			"header_credentials":             secretMap("Headers sent to the backend, by name. The simulator returns the names and never the values."),
			"query_credentials":              secretMap("Query parameters sent to the backend, by name. The simulator returns the names and never the values."),
			"client_certificate_thumbprints": defaultedList("Thumbprints of the client certificates the backend accepts."),
			"pool": emptyNestedList("Members of a pool backend (`type = \"pool\"`). Members of the lowest `priority` number take traffic first; `weight` splits it within a priority.", schema.NestedAttributeObject{
				Attributes: map[string]schema.Attribute{
					"backend_id": schema.StringAttribute{Required: true, Description: "ID of a single backend in the pool."},
					"weight":     defaultedInt("Share of the traffic within its priority.", 1),
					"priority":   defaultedInt("Priority group. 1 is tried first.", 1),
				},
			}),
			"circuit_breaker": schema.SingleNestedAttribute{
				Optional:    true,
				Description: "Stops sending to the backend for `trip_duration_seconds` after `failure_count` failures inside `interval_seconds`. Leave it out for no circuit breaker.",
				Attributes: map[string]schema.Attribute{
					"failure_count":         defaultedInt("Failures that trip the breaker.", 3),
					"interval_seconds":      defaultedFloat("Window the failures are counted in.", 60),
					"trip_duration_seconds": defaultedFloat("How long the breaker stays open.", 30),
					"error_statuses":        defaultedIntList("Exact HTTP statuses that count as a failure. Used when `status_code_ranges` is empty.", 500, 502, 503, 504),
					"status_code_ranges": emptyNestedList("Inclusive HTTP status ranges that count as a failure.", schema.NestedAttributeObject{
						Attributes: map[string]schema.Attribute{
							"min": schema.Int64Attribute{Required: true, Description: "Lowest status in the range."},
							"max": schema.Int64Attribute{Required: true, Description: "Highest status in the range."},
						},
					}),
					"error_reasons":      defaultedList("Failure reasons that count, such as `timeout`."),
					"accept_retry_after": flag("Whether a `Retry-After` header sets how long the breaker stays open.", false),
				},
			},
			"resource_id": resourceID,
		},
	}),
	register[namedValueModel](spec{
		name: "named_value",
		path: "named-values/{named_value_id}",
		doc:  "A named value that policies reference as `{{name}}`.",
		attributes: map[string]schema.Attribute{
			"display_name": required("Name policies use to reference the value."),
			"value":        secret("The value. When `secret` is true the simulator never returns it."),
			"secret":       flag("Whether the value is a secret.", false),
			"resource_id":  resourceID,
		},
	}),
	register[tagModel](spec{
		name: "tag",
		path: "tags/{tag_id}",
		doc:  "A tag that APIs, operations and products can carry.",
		attributes: map[string]schema.Attribute{
			"display_name": required("Display name."),
			"resource_id":  resourceID,
		},
	}),
	register[policyFragmentModel](spec{
		name: "policy_fragment",
		path: "policy-fragments/{fragment_id}",
		doc:  "A reusable policy fragment, included with `<include-fragment fragment-id=\"…\" />`.",
		attributes: map[string]schema.Attribute{
			"xml":         required("Fragment XML, rooted at `<fragment>`."),
			"resource_id": resourceID,
		},
	}),
}

type productModel struct {
	ID                  types.String `tfsdk:"id"`
	ProductID           types.String `tfsdk:"product_id" apim:"path"`
	Name                types.String `tfsdk:"name"`
	Description         types.String `tfsdk:"description"`
	State               types.String `tfsdk:"state"`
	RequireSubscription types.Bool   `tfsdk:"require_subscription"`
	ApprovalRequired    types.Bool   `tfsdk:"approval_required"`
	SubscriptionsLimit  types.Int64  `tfsdk:"subscriptions_limit"`
	Terms               types.String `tfsdk:"terms"`
	ResourceID          types.String `tfsdk:"resource_id" apim:"read_only"`
}

type apiModel struct {
	ID                      types.String `tfsdk:"id"`
	APIID                   types.String `tfsdk:"api_id" apim:"path"`
	Name                    types.String `tfsdk:"name"`
	Path                    types.String `tfsdk:"path"`
	UpstreamBaseURL         types.String `tfsdk:"upstream_base_url"`
	UpstreamPathPrefix      types.String `tfsdk:"upstream_path_prefix"`
	Protocols               types.List   `tfsdk:"protocols"`
	Backend                 types.String `tfsdk:"backend"`
	Products                types.List   `tfsdk:"products"`
	APIVersionSet           types.String `tfsdk:"api_version_set"`
	APIVersion              types.String `tfsdk:"api_version"`
	SubscriptionHeaderNames types.List   `tfsdk:"subscription_header_names"`
	Gateways                types.List   `tfsdk:"gateways"`
	ResourceID              types.String `tfsdk:"resource_id" apim:"read_only"`
}

type operationModel struct {
	ID          types.String `tfsdk:"id"`
	APIID       types.String `tfsdk:"api_id" apim:"path"`
	OperationID types.String `tfsdk:"operation_id" apim:"path"`
	Name        types.String `tfsdk:"name"`
	Method      types.String `tfsdk:"method"`
	URLTemplate types.String `tfsdk:"url_template"`
	Description types.String `tfsdk:"description"`
	ResourceID  types.String `tfsdk:"resource_id" apim:"read_only"`
}

type apiPolicyModel struct {
	ID    types.String `tfsdk:"id"`
	APIID types.String `tfsdk:"api_id" apim:"path"`
	XML   types.String `tfsdk:"xml"`
}

type policyModel struct {
	ID        types.String `tfsdk:"id"`
	ScopeType types.String `tfsdk:"scope_type" apim:"path"`
	ScopeName types.String `tfsdk:"scope_name" apim:"path"`
	XML       types.String `tfsdk:"xml"`
}

type productAPIModel struct {
	ID        types.String `tfsdk:"id"`
	ProductID types.String `tfsdk:"product_id" apim:"path"`
	APIID     types.String `tfsdk:"api_id" apim:"path"`
}

type subscriptionModel struct {
	ID             types.String `tfsdk:"id"`
	SubscriptionID types.String `tfsdk:"subscription_id" apim:"path"`
	Name           types.String `tfsdk:"name"`
	State          types.String `tfsdk:"state"`
	Products       types.List   `tfsdk:"products"`
	APIID          types.String `tfsdk:"api_id"`
	AllAPIs        types.Bool   `tfsdk:"all_apis"`
	ServiceScoped  types.Bool   `tfsdk:"service_scoped"`
	PrimaryKey     types.String `tfsdk:"primary_key"`
	SecondaryKey   types.String `tfsdk:"secondary_key"`
	CreatedBy      types.String `tfsdk:"created_by" apim:"read_only"`
	ResourceID     types.String `tfsdk:"resource_id" apim:"read_only"`
}

// flattenSubscriptionKeys lifts {"keys": {"primary", "secondary"}} into the
// primary_key and secondary_key fields a PUT accepts.
func flattenSubscriptionKeys(response client.Object) client.Object {
	keys, ok := response["keys"].(map[string]any)
	if !ok {
		return response
	}
	flat := maps.Clone(response)
	flat["primary_key"] = keys["primary"]
	flat["secondary_key"] = keys["secondary"]
	return flat
}

type apiVersionSetModel struct {
	ID                types.String `tfsdk:"id"`
	VersionSetID      types.String `tfsdk:"version_set_id" apim:"path"`
	DisplayName       types.String `tfsdk:"display_name"`
	Description       types.String `tfsdk:"description"`
	VersioningScheme  types.String `tfsdk:"versioning_scheme"`
	VersionHeaderName types.String `tfsdk:"version_header_name"`
	VersionQueryName  types.String `tfsdk:"version_query_name"`
	ResourceID        types.String `tfsdk:"resource_id" apim:"read_only"`
}

type groupModel struct {
	ID          types.String `tfsdk:"id"`
	GroupID     types.String `tfsdk:"group_id" apim:"path"`
	Name        types.String `tfsdk:"name"`
	Description types.String `tfsdk:"description"`
	ExternalID  types.String `tfsdk:"external_id"`
	Type        types.String `tfsdk:"type"`
	ResourceID  types.String `tfsdk:"resource_id" apim:"read_only"`
}

type userModel struct {
	ID           types.String `tfsdk:"id"`
	UserID       types.String `tfsdk:"user_id" apim:"path"`
	Email        types.String `tfsdk:"email"`
	FirstName    types.String `tfsdk:"first_name"`
	LastName     types.String `tfsdk:"last_name"`
	Note         types.String `tfsdk:"note"`
	State        types.String `tfsdk:"state"`
	Confirmation types.String `tfsdk:"confirmation"`
	Name         types.String `tfsdk:"name" apim:"read_only"`
	ResourceID   types.String `tfsdk:"resource_id" apim:"read_only"`
}

type loggerModel struct {
	ID               types.String `tfsdk:"id"`
	LoggerID         types.String `tfsdk:"logger_id" apim:"path"`
	LoggerType       types.String `tfsdk:"logger_type"`
	Description      types.String `tfsdk:"description"`
	Buffered         types.Bool   `tfsdk:"buffered"`
	TargetResourceID types.String `tfsdk:"target_resource_id"`
	ResourceID       types.String `tfsdk:"resource_id" apim:"read_only"`
}

type diagnosticModel struct {
	ID                      types.String  `tfsdk:"id"`
	DiagnosticID            types.String  `tfsdk:"diagnostic_id" apim:"path"`
	LoggerID                types.String  `tfsdk:"logger_id"`
	AlwaysLogErrors         types.Bool    `tfsdk:"always_log_errors"`
	HTTPCorrelationProtocol types.String  `tfsdk:"http_correlation_protocol"`
	LogClientIP             types.Bool    `tfsdk:"log_client_ip"`
	SamplingPercentage      types.Float64 `tfsdk:"sampling_percentage"`
	Verbosity               types.String  `tfsdk:"verbosity"`
	OperationNameFormat     types.String  `tfsdk:"operation_name_format"`
	ResourceID              types.String  `tfsdk:"resource_id" apim:"read_only"`
}

type globalSchemaModel struct {
	ID          types.String `tfsdk:"id"`
	SchemaID    types.String `tfsdk:"schema_id" apim:"path"`
	Type        types.String `tfsdk:"type"`
	Value       types.String `tfsdk:"value"`
	Description types.String `tfsdk:"description"`
	ResourceID  types.String `tfsdk:"resource_id" apim:"read_only"`
}

type workspaceModel struct {
	ID          types.String `tfsdk:"id"`
	WorkspaceID types.String `tfsdk:"workspace_id" apim:"path"`
	DisplayName types.String `tfsdk:"display_name"`
	Description types.String `tfsdk:"description"`
	Gateways    types.List   `tfsdk:"gateways"`
	ResourceID  types.String `tfsdk:"resource_id" apim:"read_only"`
}

type workspaceGatewayModel struct {
	ID          types.String `tfsdk:"id"`
	GatewayID   types.String `tfsdk:"gateway_id" apim:"path"`
	DisplayName types.String `tfsdk:"display_name"`
	Description types.String `tfsdk:"description"`
	HostNames   types.List   `tfsdk:"host_names"`
	ResourceID  types.String `tfsdk:"resource_id" apim:"read_only"`
}

type backendModel struct {
	ID            types.String `tfsdk:"id"`
	BackendID     types.String `tfsdk:"backend_id" apim:"path"`
	URL           types.String `tfsdk:"url"`
	Description   types.String `tfsdk:"description"`
	Type          types.String `tfsdk:"type"`
	AuthType      types.String `tfsdk:"auth_type"`
	BasicUsername types.String `tfsdk:"basic_username"`
	BasicPassword types.String `tfsdk:"basic_password"`

	ManagedIdentityResource      types.String `tfsdk:"managed_identity_resource"`
	AuthorizationScheme          types.String `tfsdk:"authorization_scheme"`
	AuthorizationParameter       types.String `tfsdk:"authorization_parameter"`
	HeaderCredentials            types.Map    `tfsdk:"header_credentials"`
	QueryCredentials             types.Map    `tfsdk:"query_credentials"`
	ClientCertificateThumbprints types.List   `tfsdk:"client_certificate_thumbprints"`
	Pool                         types.List   `tfsdk:"pool"`
	CircuitBreaker               types.Object `tfsdk:"circuit_breaker"`

	ResourceID types.String `tfsdk:"resource_id" apim:"read_only"`
}

type namedValueModel struct {
	ID           types.String `tfsdk:"id"`
	NamedValueID types.String `tfsdk:"named_value_id" apim:"path"`
	DisplayName  types.String `tfsdk:"display_name"`
	Value        types.String `tfsdk:"value"`
	Secret       types.Bool   `tfsdk:"secret"`
	ResourceID   types.String `tfsdk:"resource_id" apim:"read_only"`
}

type tagModel struct {
	ID          types.String `tfsdk:"id"`
	TagID       types.String `tfsdk:"tag_id" apim:"path"`
	DisplayName types.String `tfsdk:"display_name"`
	ResourceID  types.String `tfsdk:"resource_id" apim:"read_only"`
}

type policyFragmentModel struct {
	ID         types.String `tfsdk:"id"`
	FragmentID types.String `tfsdk:"fragment_id" apim:"path"`
	XML        types.String `tfsdk:"xml"`
	ResourceID types.String `tfsdk:"resource_id" apim:"read_only"`
}
