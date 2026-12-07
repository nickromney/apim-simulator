# APIM Simulator Walkthrough: Tutorial 10

Generated from a live run against the local repository.

Companion script: [tutorial10.sh](tutorials/apim-get-started/tutorial10.sh)

```bash
set -euo pipefail
tutorial_cleanup_and_wait
./docs/tutorials/apim-get-started/tutorial10.sh --setup
./docs/tutorials/apim-get-started/tutorial10.sh --verify

```

```output
Starting tutorial 10 stack with docker compose
Compose files:
  - ./compose.yml
  - ./compose.public.yml
Running:
  docker compose \
    -f ./compose.yml \
    -f ./compose.public.yml \
    up --build -d
Waiting for gateway health at http://localhost:8000/apim/health
Running Bruno CLI: import, edit settings/policies, three calls, throttling, export
00-get-management-token (200 OK) - 77 ms
Tests
   ✓ Get management token
01-remove-previous-demo-subscription (404 Not Found) - 4 ms
Tests
   ✓ Remove previous demo subscription
02-import-openapi (200 OK) - 4 ms
Tests
   ✓ Import OpenAPI
03-create-published-product (200 OK) - 5 ms
Tests
   ✓ Create published product
04-edit-api-settings-and-attach-product (200 OK) - 5 ms
Tests
   ✓ Edit API settings and attach product
05-create-scoped-subscription (200 OK) - 6 ms
Tests
   ✓ Create scoped subscription
06-apply-custom-header-and-rate-limit (200 OK) - 6 ms
Tests
   ✓ Apply custom header and rate limit
07-test-gateway-call-1 (200 OK) - 56 ms
Tests
   ✓ Test gateway call 1
08-test-gateway-call-2 (200 OK) - 5 ms
Tests
   ✓ Test gateway call 2
09-test-gateway-call-3 (200 OK) - 4 ms
Tests
   ✓ Test gateway call 3
10-verify-throttling (429 Too Many Requests) - 2 ms
Tests
   ✓ Verify throttling
11-export-reusable-openapi (200 OK) - 3 ms
Tests
   ✓ Export reusable OpenAPI

📊 Execution Summary
┌───────────────┬────────────────┐
│ Metric        │     Result     │
├───────────────┼────────────────┤
│ Status        │     ✓ PASS     │
├───────────────┼────────────────┤
│ Requests      │ 12 (12 Passed) │
├───────────────┼────────────────┤
│ Tests         │     12/12      │
├───────────────┼────────────────┤
│ Assertions    │      0/0       │
├───────────────┼────────────────┤
│ Duration (ms) │      824       │
└───────────────┴────────────────┘
Setup complete. Run ./docs/tutorials/apim-get-started/tutorial10.sh --verify to repeat the Bruno workflow.
Running Bruno CLI: import, edit settings/policies, three calls, throttling, export
00-get-management-token (200 OK) - 13 ms
Tests
   ✓ Get management token
01-remove-previous-demo-subscription (200 OK) - 7 ms
Tests
   ✓ Remove previous demo subscription
02-import-openapi (200 OK) - 6 ms
Tests
   ✓ Import OpenAPI
03-create-published-product (200 OK) - 5 ms
Tests
   ✓ Create published product
04-edit-api-settings-and-attach-product (200 OK) - 6 ms
Tests
   ✓ Edit API settings and attach product
05-create-scoped-subscription (200 OK) - 7 ms
Tests
   ✓ Create scoped subscription
06-apply-custom-header-and-rate-limit (200 OK) - 7 ms
Tests
   ✓ Apply custom header and rate limit
07-test-gateway-call-1 (200 OK) - 9 ms
Tests
   ✓ Test gateway call 1
08-test-gateway-call-2 (200 OK) - 11 ms
Tests
   ✓ Test gateway call 2
09-test-gateway-call-3 (200 OK) - 6 ms
Tests
   ✓ Test gateway call 3
10-verify-throttling (429 Too Many Requests) - 5 ms
Tests
   ✓ Verify throttling
11-export-reusable-openapi (200 OK) - 4 ms
Tests
   ✓ Export reusable OpenAPI

📊 Execution Summary
┌───────────────┬────────────────┐
│ Metric        │     Result     │
├───────────────┼────────────────┤
│ Status        │     ✓ PASS     │
├───────────────┼────────────────┤
│ Requests      │ 12 (12 Passed) │
├───────────────┼────────────────┤
│ Tests         │     12/12      │
├───────────────┼────────────────┤
│ Assertions    │      0/0       │
├───────────────┼────────────────┤
│ Duration (ms) │      736       │
└───────────────┴────────────────┘
```
