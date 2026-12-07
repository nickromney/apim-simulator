// Package provider is the apimsim Terraform provider: it configures a running
// APIM simulator through its management API.
package provider

import (
	"cmp"
	"context"
	"os"

	"github.com/hashicorp/terraform-plugin-framework/datasource"
	"github.com/hashicorp/terraform-plugin-framework/provider"
	"github.com/hashicorp/terraform-plugin-framework/provider/schema"
	"github.com/hashicorp/terraform-plugin-framework/resource"
	"github.com/hashicorp/terraform-plugin-framework/types"

	"github.com/nickromney/apim-simulator/terraform-provider-apimsim/internal/client"
)

const defaultEndpoint = "http://localhost:8000"

type apimsimProvider struct {
	version string
}

var _ provider.Provider = (*apimsimProvider)(nil)

// New returns the provider factory providerserver.Serve expects.
func New(version string) func() provider.Provider {
	return func() provider.Provider { return &apimsimProvider{version: version} }
}

func (p *apimsimProvider) Metadata(_ context.Context, _ provider.MetadataRequest, resp *provider.MetadataResponse) {
	resp.TypeName = "apimsim"
	resp.Version = p.version
}

func (p *apimsimProvider) Schema(_ context.Context, _ provider.SchemaRequest, resp *provider.SchemaResponse) {
	resp.Schema = schema.Schema{
		Description: "Configures a running APIM simulator through its management API.",
		Attributes: map[string]schema.Attribute{
			"endpoint": schema.StringAttribute{
				Optional:    true,
				Description: "Simulator base URL. Defaults to `APIMSIM_ENDPOINT`, then " + defaultEndpoint + ".",
			},
			"client_id": schema.StringAttribute{
				Optional:    true,
				Description: "Client ID of a `control_plane.local_clients` entry. Defaults to `APIMSIM_CLIENT_ID`. Set it with `client_secret`; the provider fetches and renews management tokens itself.",
			},
			"client_secret": schema.StringAttribute{
				Optional:    true,
				Sensitive:   true,
				Description: "Secret for `client_id`. Defaults to `APIMSIM_CLIENT_SECRET`.",
			},
			"token": schema.StringAttribute{
				Optional:    true,
				Sensitive:   true,
				Description: "An already issued management bearer token, instead of `client_id` and `client_secret`. It cannot be renewed and ends when it expires or the simulator restarts. Defaults to `APIMSIM_TOKEN`.",
			},
		},
	}
}

type providerConfig struct {
	Endpoint     types.String `tfsdk:"endpoint"`
	ClientID     types.String `tfsdk:"client_id"`
	ClientSecret types.String `tfsdk:"client_secret"`
	Token        types.String `tfsdk:"token"`
}

func (p *apimsimProvider) Configure(ctx context.Context, req provider.ConfigureRequest, resp *provider.ConfigureResponse) {
	var cfg providerConfig
	resp.Diagnostics.Append(req.Config.Get(ctx, &cfg)...)
	if resp.Diagnostics.HasError() {
		return
	}
	if cfg.Endpoint.IsUnknown() || cfg.ClientID.IsUnknown() || cfg.ClientSecret.IsUnknown() || cfg.Token.IsUnknown() {
		resp.Diagnostics.AddError(
			"Provider configuration is not known yet",
			"endpoint, client_id, client_secret and token must be known at plan time; they cannot come from a resource that is not created yet.",
		)
		return
	}
	endpoint := cmp.Or(cfg.Endpoint.ValueString(), os.Getenv("APIMSIM_ENDPOINT"), defaultEndpoint)
	creds := client.Credentials{
		ClientID:     cmp.Or(cfg.ClientID.ValueString(), os.Getenv("APIMSIM_CLIENT_ID")),
		ClientSecret: cmp.Or(cfg.ClientSecret.ValueString(), os.Getenv("APIMSIM_CLIENT_SECRET")),
		Token:        cmp.Or(cfg.Token.ValueString(), os.Getenv("APIMSIM_TOKEN")),
	}
	if err := creds.Validate(); err != nil {
		resp.Diagnostics.AddError("Invalid provider credentials", err.Error())
		return
	}

	resp.ResourceData = client.New(endpoint, creds, nil)
}

func (p *apimsimProvider) Resources(context.Context) []func() resource.Resource {
	return resources
}

func (p *apimsimProvider) DataSources(context.Context) []func() datasource.DataSource {
	return nil
}
