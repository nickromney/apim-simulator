# APIM Simulator Walkthrough: Tutorial 09

Generated from a live run against the local repository.

Companion script: [tutorial09.sh](tutorials/apim-get-started/tutorial09.sh)

```bash
set -euo pipefail
tutorial_cleanup_and_wait
./docs/tutorials/apim-get-started/tutorial09.sh --setup
./docs/tutorials/apim-get-started/tutorial09.sh --verify

```

```output
Starting tutorial 09 stack with docker compose
Compose files:
  - ./compose.yml
  - ./compose.public.yml
  - ./compose.ui.yml
Running:
  docker compose \
    -f ./compose.yml \
    -f ./compose.public.yml \
    -f ./compose.ui.yml \
    up -d
Waiting for gateway health at http://localhost:8000/apim/health
Waiting for operator console at http://localhost:3007
Creating approval-gated product 'portal-premium'
{
  "approval_required": true,
  "id": "portal-premium",
  "state": "published"
}

Creating API 'portal-hello' attached to 'portal-premium'
{
  "id": "portal-hello",
  "path": "portal-hello",
  "products": [
    "portal-premium"
  ]
}

Adding a health operation so the portal try-it console has a target

Creating a clean draft and publishing the baseline
Uploading a PNG to the draft media library
Anonymous draft image: HTTP 404
Saving draft title, styles, logo, and a new page
{
  "draft_visible": true,
  "status_code": 200
}
{
  "draft_private": true
}
Publishing the saved draft
Anonymous published image: HTTP 200

Requesting a subscription from the portal as 'demo-dev'
$ curl -sS -X POST -H "X-Apim-Portal-User: demo-dev" "http://localhost:8000/apim/portal/subscriptions" --data '{"product_id":"portal-premium"}'
{
  "id": "demo-dev-portal-premium",
  "primary_key": "sub-demo-dev-portal-premium-primary",
  "state": "submitted"
}

A submitted subscription cannot call the API yet
$ curl -i -H "Ocp-Apim-Subscription-Key: sub-demo-dev-portal-premium-primary" "http://localhost:8000/portal-hello/health"
{
  "message": "Access denied due to invalid subscription key. Make sure to provide a valid key for an active subscription.",
  "status_code": 401
}

Approving the subscription as the operator
{
  "id": "demo-dev-portal-premium",
  "state": "active"
}

The approved subscription can call the API
{
  "path": "/api/health",
  "status": "ok"
}

Portal page is available at http://localhost:8000/apim/portal
Portal editor is available at http://localhost:8000/apim/portal/editor
Operator console is available at http://localhost:3007

Setup complete. Run ./docs/tutorials/apim-get-started/tutorial09.sh --verify to validate the portal loop.
Verifying the customized and published developer portal
{
  "accent_color": "#663399",
  "body_font": "serif",
  "button_radius": "pill",
  "button_style": "outline",
  "heading_font": "monospace",
  "page": "getting-started",
  "site_title": "Tutorial Developer Portal",
  "theme": "dark"
}
Anonymous published image: HTTP 200
{
  "page_visible": true,
  "status_code": 200
}
$ curl -i "http://localhost:8000/apim/portal"
{
  "status_code": 200,
  "styles_visible": true
}

$ curl -sS -H "X-Apim-Portal-User: demo-dev" "http://localhost:8000/apim/portal/catalog"
{
  "api_ids": [
    "portal-hello"
  ],
  "approval_required": true,
  "product_id": "portal-premium"
}

$ curl -sS -H "X-Apim-Portal-User: demo-dev" "http://localhost:8000/apim/portal/subscriptions"
{
  "id": "demo-dev-portal-premium",
  "state": "active"
}

$ curl -sS -H "Ocp-Apim-Subscription-Key: sub-demo-dev-portal-premium-primary" "http://localhost:8000/portal-hello/health"
{
  "path": "/api/health",
  "status": "ok"
}

```
