package provider

import (
	"context"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/hashicorp/terraform-plugin-framework/resource"
	"github.com/hashicorp/terraform-plugin-framework/tfsdk"
	"github.com/hashicorp/terraform-plugin-go/tftypes"

	"github.com/nickromney/apim-simulator/terraform-provider-apimsim/internal/client"
)

// A product with subscriptions cannot be deleted on its own, so destroying one
// must ask for its subscriptions to go too.
func TestDestroyingAProductDeletesItsSubscriptions(t *testing.T) {
	var got string
	server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		got = r.Method + " " + r.URL.RequestURI()
		w.WriteHeader(http.StatusNoContent)
	}))
	defer server.Close()

	ctx := context.Background()
	product := resources[0]().(*managedResource[productModel])
	product.client = client.New(server.URL, client.Credentials{}, nil)
	var schema resource.SchemaResponse
	product.Schema(ctx, resource.SchemaRequest{}, &schema)
	object := schema.Schema.Type().TerraformType(ctx).(tftypes.Object)
	values := map[string]tftypes.Value{}
	for name, kind := range object.AttributeTypes {
		values[name] = tftypes.NewValue(kind, nil)
	}
	values["product_id"] = tftypes.NewValue(tftypes.String, "gold")

	resp := &resource.DeleteResponse{}
	product.Delete(ctx, resource.DeleteRequest{State: tfsdk.State{Schema: schema.Schema, Raw: tftypes.NewValue(object, values)}}, resp)

	if resp.Diagnostics.HasError() {
		t.Fatal(resp.Diagnostics)
	}
	if want := "DELETE /apim/management/products/gold?deleteSubscriptions=true"; got != want {
		t.Fatalf("sent %q, want %q", got, want)
	}
}
