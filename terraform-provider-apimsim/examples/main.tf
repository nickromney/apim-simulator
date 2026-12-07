terraform {
  required_providers {
    apimsim = {
      source = "nickromney/apimsim"
    }
  }
}

# Reads APIMSIM_ENDPOINT, APIMSIM_CLIENT_ID and APIMSIM_CLIENT_SECRET when
# these are not set. The client must be listed in the simulator's
# control_plane.local_clients with the contributor role. Set APIMSIM_TOKEN
# instead to use an already issued token.
provider "apimsim" {
  endpoint = "http://localhost:8000"
}

resource "apimsim_product" "starter" {
  product_id  = "starter"
  name        = "Starter"
  description = "Free tier"
  state       = "published"
}

resource "apimsim_named_value" "greeting" {
  named_value_id = "greeting"
  display_name   = "greeting"
  value          = "hello from terraform"
}

resource "apimsim_api" "echo" {
  api_id            = "echo"
  name              = "Echo"
  path              = "echo"
  upstream_base_url = "http://mock-backend:8080"
  products          = [apimsim_product.starter.product_id]
}

resource "apimsim_api_operation" "get_item" {
  api_id       = apimsim_api.echo.api_id
  operation_id = "get-item"
  name         = "Get item"
  url_template = "/items/{id}"
}

resource "apimsim_api_policy" "echo" {
  api_id = apimsim_api.echo.api_id
  xml    = <<-XML
    <policies>
      <inbound>
        <base />
        <set-header name="x-greeting" exists-action="override">
          <value>{{greeting}}</value>
        </set-header>
      </inbound>
      <backend><base /></backend>
      <outbound><base /></outbound>
      <on-error><base /></on-error>
    </policies>
  XML

  # The simulator rejects a policy that names an unknown {{named value}}.
  depends_on = [apimsim_named_value.greeting]
}

# A backend that exists only when a variable asks for it.
variable "content_safety" {
  type = object({
    url = string
    key = string
  })
  default = null
}

resource "apimsim_backend" "content_safety" {
  count      = var.content_safety == null ? 0 : 1
  backend_id = "content-safety"
  url        = var.content_safety.url
  header_credentials = {
    "ocp-apim-subscription-key" = var.content_safety.key
  }
}

# The global policy. Destroying it restores the simulator's default.
resource "apimsim_policy" "gateway" {
  scope_type = "gateway"
  scope_name = "global"
  xml        = <<-XML
    <policies>
      <inbound><base /></inbound>
      <backend><forward-request /></backend>
      <outbound><base /></outbound>
      <on-error><base /></on-error>
    </policies>
  XML
}
