package provider

import (
	"context"

	"github.com/hashicorp/terraform-plugin-framework/attr"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/booldefault"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/listdefault"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/planmodifier"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/stringdefault"
	"github.com/hashicorp/terraform-plugin-framework/resource/schema/stringplanmodifier"
	"github.com/hashicorp/terraform-plugin-framework/schema/validator"
	"github.com/hashicorp/terraform-plugin-framework/types"
)

// Attribute constructors. Every attribute the server gives a default to is
// declared with that same default, so leaving it out of configuration resets
// it rather than leaving the old value behind. The round-trip contract test in
// tests/test_management_round_trip.py keeps the server side of that honest.

func required(doc string) schema.StringAttribute {
	return schema.StringAttribute{Required: true, Description: doc}
}

func optional(doc string) schema.StringAttribute {
	return schema.StringAttribute{Optional: true, Description: doc}
}

// secret is write-only on the server: it comes back masked, so Terraform keeps
// the configured value and cannot detect a change made outside it.
func secret(doc string) schema.StringAttribute {
	return schema.StringAttribute{Optional: true, Sensitive: true, Description: doc}
}

func defaulted(doc, value string) schema.StringAttribute {
	return schema.StringAttribute{Optional: true, Computed: true, Default: stringdefault.StaticString(value), Description: doc}
}

func flag(doc string, value bool) schema.BoolAttribute {
	return schema.BoolAttribute{Optional: true, Computed: true, Default: booldefault.StaticBool(value), Description: doc}
}

// derivedList is a computedList the server fills in when it is empty, so an
// empty list is rejected. As with any optional and computed attribute,
// removing it from configuration keeps the last value.
func derivedList(doc string) schema.ListAttribute {
	attribute := computedList(doc)
	attribute.Validators = []validator.List{nonEmpty{}}
	return attribute
}

func optionalBool(doc string) schema.BoolAttribute {
	return schema.BoolAttribute{Optional: true, Description: doc}
}

func optionalFloat(doc string) schema.Float64Attribute {
	return schema.Float64Attribute{Optional: true, Description: doc}
}

func optionalInt(doc string) schema.Int64Attribute {
	return schema.Int64Attribute{Optional: true, Description: doc}
}

func optionalList(doc string) schema.ListAttribute {
	return schema.ListAttribute{Optional: true, ElementType: types.StringType, Description: doc}
}

// computedList is a list the server keeps or works out when configuration
// leaves it out: an API's products, which apimsim_product_api also writes, or
// a workspace's gateways, which default to the managed gateway. Left out, it
// is unknown in any plan that updates the resource, so the PUT leaves it out
// and the server decides. Carrying the state value forward instead would send
// stale values back. Set it to [] to clear it.
func computedList(doc string) schema.ListAttribute {
	return schema.ListAttribute{
		Optional:    true,
		Computed:    true,
		ElementType: types.StringType,
		Description: doc,
	}
}

// generatedSecret is a secret the server makes up when configuration leaves
// it out, such as a subscription key. It is read back in plain text, so a
// change made outside Terraform shows up in state.
func generatedSecret(doc string) schema.StringAttribute {
	return schema.StringAttribute{
		Optional:      true,
		Computed:      true,
		Sensitive:     true,
		Description:   doc,
		PlanModifiers: []planmodifier.String{stringplanmodifier.UseStateForUnknown()},
	}
}

// nonEmpty rejects an empty list, for lists where the server turns [] into a
// default of its own: Terraform would see a value it did not plan and fail.
type nonEmpty struct{}

func (nonEmpty) Description(context.Context) string {
	return "must not be empty; leave it out to use the simulator's default"
}

func (v nonEmpty) MarkdownDescription(ctx context.Context) string { return v.Description(ctx) }

func (v nonEmpty) ValidateList(ctx context.Context, req validator.ListRequest, resp *validator.ListResponse) {
	if !req.ConfigValue.IsNull() && !req.ConfigValue.IsUnknown() && len(req.ConfigValue.Elements()) == 0 {
		resp.Diagnostics.AddAttributeError(req.Path, "Empty list", v.Description(ctx))
	}
}

func defaultedList(doc string, values ...string) schema.ListAttribute {
	elements := make([]attr.Value, len(values))
	for i, v := range values {
		elements[i] = types.StringValue(v)
	}
	return schema.ListAttribute{
		Optional:    true,
		Computed:    true,
		ElementType: types.StringType,
		Default:     listdefault.StaticValue(types.ListValueMust(types.StringType, elements)),
		Description: doc,
	}
}

func computedString(doc string) schema.StringAttribute {
	return schema.StringAttribute{
		Computed:      true,
		Description:   doc,
		PlanModifiers: []planmodifier.String{stringplanmodifier.UseStateForUnknown()},
	}
}

// resourceID is the Azure-style ID the simulator reports for most resources.
var resourceID = schema.StringAttribute{
	Computed:      true,
	Description:   "Azure-style resource ID reported by the simulator.",
	PlanModifiers: []planmodifier.String{stringplanmodifier.UseStateForUnknown()},
}
