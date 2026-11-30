package provider

import (
	"context"
	"testing"

	"github.com/hashicorp/terraform-plugin-framework/attr"
	"github.com/hashicorp/terraform-plugin-framework/path"
	"github.com/hashicorp/terraform-plugin-framework/schema/validator"
	"github.com/hashicorp/terraform-plugin-framework/types"
)

// An empty host_names would make the server derive a host name that
// Terraform did not plan, so the provider rejects it before any request.
func TestNonEmptyRejectsOnlyAnEmptyList(t *testing.T) {
	cases := map[string]struct {
		value types.List
		fails bool
	}{
		"empty":   {types.ListValueMust(types.StringType, []attr.Value{}), true},
		"one":     {types.ListValueMust(types.StringType, []attr.Value{types.StringValue("a.example.test")}), false},
		"null":    {types.ListNull(types.StringType), false},
		"unknown": {types.ListUnknown(types.StringType), false},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			resp := &validator.ListResponse{}
			nonEmpty{}.ValidateList(context.Background(), validator.ListRequest{Path: path.Root("host_names"), ConfigValue: tc.value}, resp)
			if resp.Diagnostics.HasError() != tc.fails {
				t.Fatalf("HasError = %v, want %v: %v", resp.Diagnostics.HasError(), tc.fails, resp.Diagnostics)
			}
		})
	}
}
