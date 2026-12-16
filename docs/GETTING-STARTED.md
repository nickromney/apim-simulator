# Getting started: make a call, request access, follow the request

In this journey you will run the local simulator, call an anonymous API, request a subscription, call a protected API, and explain the result using a trace. Allow about 15 minutes after the first Docker build. No Azure account or cloud deployment is needed. This is an independent, unofficial project.

Use the default `make up` fixture for this journey. Other examples have different routes, identities and access rules. Run terminal commands from the repository root. You need Docker running and host port `8000` available; the first build downloads images and dependencies. If Docker asks for access to `dhi.io`, see [container images and public alternatives](CONTAINER-IMAGES.md#use-public-images-instead).

## 1. Start the local stack

First check your machine. `make prereqs` prints `FAIL` with a fix for anything that would stop `make up`, and ends with `Ready for make up` when nothing does.

```bash
make prereqs
make up
curl -i http://localhost:8000/apim/health
```

**Checkpoint:** `make up` ends with a `Ready:` line that lists the gateway, portal and console addresses, and the health request returns `200`. `make up` returns only once the gateway can take requests. If it fails, it runs the `make prereqs` checks and prints the cause with its fix.

There are two browser interfaces and one gateway:

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="images/start-page-dark.png">
  <img src="images/start-page-light.png" alt="The start page at http://localhost:8000, which lists the gateway, portal and console addresses.">
</picture>

| Address | Use it for |
| --- | --- |
| [http://localhost:8000](http://localhost:8000/) | Sending API requests to the gateway; opened in a browser, it lists these addresses and a call to try |
| [http://localhost:8000/apim/portal](http://localhost:8000/apim/portal#getting-started) | Discovering APIs and obtaining a consumer subscription key |
| [http://localhost:8000/apim/console/](http://localhost:8000/apim/console/) | Managing APIs and inspecting traces as an operator |

The gateway serves both the portal and the console, and both work with that gateway; API traffic goes from the caller to the gateway and then, when allowed, to the backend.

## 2. Make your first API call

```bash
curl -i 'http://localhost:8000/api/echo?lesson=getting-started'
```

**Checkpoint:** `200`, a JSON response with `"ok": true`, method `GET`, and path `/api/echo?lesson=getting-started`. Read the response headers as well as the body.

The mock backend echoes what it received. This route allows anonymous access: you have proved that a request can pass through the gateway to the backend, without supplying a credential.

To watch requests arrive one line each, start the stack with `APIM_LOG_FORMAT=text make up` and follow it with `make logs`. Each line has the time, method, path, status and duration, and a refused call says why. Without the setting the log is JSON.

## 3. Reach the subscription gate

```bash
curl -i http://localhost:8000/demo/echo
```

**Checkpoint:** `401`. This is the expected result for this fixture, not a broken setup. `/demo/echo` reaches the same echo backend, but its product requires a subscription key. The gateway rejects this call before forwarding it.

## 4. Request access in the developer portal

Open [the developer portal](http://localhost:8000/apim/portal#getting-started).

1. Next to **Viewing as**, keep **Demo Developer (demo-dev)** selected. This local fixture has no sign-in.
2. In **Product catalog**, find **API learning demo**, marked **subscription required**. It contains the **Subscription demo** API.
3. Choose **Request subscription** once.
4. In **My subscriptions**, find the new subscription and check its state is **active**. Its **Primary key** is the consumer credential you will use for this product.

**Checkpoint:** an active subscription and a generated primary key are visible. An API is the callable contract; a product groups APIs and gives consumers a way to obtain access to them. This default product grants access immediately. Products in other fixtures may require operator approval and leave requests **submitted**.

## 5. Send the protected call with your key

In **Explore an API**:

1. Choose **Subscription demo** in **API** and **Original** in **Version**.
2. In **Subscription key**, select the subscription you just created, marked **active**.
3. In the embedded Scalar reference, open the **Echo** operation and choose **Test Request**.
4. Check the request is `GET http://localhost:8000/demo/echo`, then choose **Send**.

**Checkpoint:** Scalar shows `200` and the echoed JSON. The backend's echoed path is `/api/echo`: the gateway maps the public `/demo` prefix to the backend's `/api` prefix. Selecting the subscription supplies the `Ocp-Apim-Subscription-Key` header to Scalar.

Use **Quick operation check** → **Send** below the reference if you want the same call in the portal's smaller client.

You have passed a subscription check. That does not establish a human user's identity or permission to edit a particular business record. Those are separate checks, covered in the [API and auth lesson](API-BASICS.md#4-access-keys-identity-and-browser-permission-are-different-checks).

## 6. Change one thing and predict the result

Choose **none** in **Subscription key**, then reopen **Test Request** and send again. Expect `401`. Select your active subscription again, reopen the request client and send: expect `200`.

For an invalid-key case, use:

```bash
curl -i http://localhost:8000/demo/echo \
  -H 'Ocp-Apim-Subscription-Key: invalid-demo-key'
```

**Checkpoint:** missing and invalid keys return `401`; the active key returns `200`; anonymous `/api/echo` still returns `200`. The difference is the route's access contract, not which screen sends the request.

## 7. See what the gateway did

As on Azure, the gateway traces a call only for someone signed in to manage it. The operator console's **Test** tab does this for you, as the **Test** tab in the Azure portal does.

Open [the operator console](http://localhost:8000/apim/console/):

1. Wait for **Connected**. The console connects by itself and signs in as the default fixture's local client (`local-dev-client`), which is separate from your consumer key. To use another local client, choose **Sign out**.
2. Select **APIs** in the menu, the **Subscription demo** API and its **Echo** operation, then choose **Test**.
3. Paste your active key into **Subscription key** and choose **Send request**. Expect `200` again: tracing observes the call without changing its access requirements.
4. Read the timeline under the response. It shows the selected route, the upstream URL and each policy step. The upstream should be `http://mock-backend:8080/api/echo`.
5. Choose **Request traces**. The list updates every few seconds while it is open. Under **Trace ledger**, select the same call and expand **Raw trace**; note its `trace_id`. The forwarding attempt count should be `1`.

**Checkpoint:** the console call has a trace; the earlier Scalar calls appear under **Requests** but have no trace, because they carried no debug token.

You can also read that trace directly:

```bash
curl -H "Authorization: Bearer $TOKEN" 'http://localhost:8000/apim/trace/<trace-id>'
```

`$TOKEN` is a management bearer token; [Debug your APIs](tutorials/apim-get-started/06-debug-your-apis.md) shows how to get one and how to trace a call from a terminal.

The missing-key `401` from step 6 does not create a trace entry: the subscription gate runs before policy tracing starts. Traces may include demo headers and bodies, which is why reading one needs sign-in.

**Checkpoint:** you can explain both outcomes: the allowed call's trace shows the echo backend; the rejected call stopped at the subscription gate before that stage. A status code tells you the result; a captured trace explains the stages the request reached.

## If a checkpoint does not match

| Symptom | Check next |
| --- | --- |
| Connection refused or no health `200` | Docker is running, `make up` completed, and no other stack owns port `8000`. Use the [address guide](LOCAL-ADDRESSES.md) if you chose another stack slot. |
| **API learning demo** is missing | You are using the default fixture and **Demo Developer**. Existing management edits or another example can change the catalog; follow the [backup/reset guide](LOCAL-LIFECYCLE.md) before resetting anything. |
| Key dropdown is empty | The request succeeded, a subscription is listed under the same demo user, and its state is **active**. Reload the portal if needed. |
| Selected key still returns `401` | The selected subscription is active, the route is `/demo/echo`, and the Scalar request includes `Ocp-Apim-Subscription-Key`. Reopen **Test Request** after changing the key. |
| Console connection fails | The console manages the gateway that serves it, so check that the port in its address is your stack's: `8000` by default. If it asks you to sign in, choose **Use the local demo client**. |
| No request trace appears | Send the call from the console's **Test** tab, or with a debug token; the open trace list picks it up within a few seconds. Traces are in memory and disappear on a gateway restart. |

## Finish, then choose the next question

The default runtime configuration and your new subscription are temporary. [Save anything you want to keep](LOCAL-LIFECYCLE.md) before stopping or restarting the gateway. To stop the default core stack only:

```bash
docker compose -f compose.yml -f compose.public.yml down
```

Continue with [API basics](API-BASICS.md) for the request and access model, the [OIDC walkthrough](walkthrough-oidc-gateway.md) for bearer tokens and role checks, or the [starter recipe](APIM-STARTER-RECIPE.md) to put your own backend behind the gateway. Each builds on the request you can now explain.
