# Annotated catalog demo

A real HTTP service built with class-based annotated APIs, ordinary typed Terrane models, and AOT-compiled templates. One in-memory catalog is seeded at startup; GET/search/quotes read it, PUT and PATCH update it, and DELETE removes items. HEAD checks existence without a body, and OPTIONS advertises the item resource's methods. A separate site serves template-backed HTML pages, Stoplight Elements documentation, and static assets.

From the Terrane repository root:

```console
terrane run packages/http-server/demo
```

Terrane builds the declared HTTP and template consumer tools automatically. The default address is `127.0.0.1:3187`. Pass a different address as the application's first argument when launching its built executable.
Port `0` requests an OS-assigned port. The startup line reports the actual bound listener; the service transfers that same listener into the application without reserving and releasing a port.

## Development OAuth provider

The demo includes a deliberately **non-production**, in-memory OAuth provider. It has a fixed `demo-user`, no passwords and no real OpenAI credentials. The informational `/oauth` page is always available; authorization, consent, token, callback and protected-resource routes require `--oauth` and a direct loopback peer.

```console
terrane run packages/http-server/demo -- 127.0.0.1:3187 --oauth
```

Open `/oauth` to explore it. The public client ID is `terrane-demo`, its scope is `demo.read`, and registered redirect URIs are HTTP loopback addresses with the exact path `/oauth/callback` (a dynamic port is permitted). External redirects, fragments, userinfo and ambiguous authorization parameters are rejected.

| Route | Behavior |
| --- | --- |
| `GET /oauth/authorize` | Validate authorization-code/S256 PKCE parameters and show explicit consent. |
| `POST /oauth/authorize` | Approve or deny one pending request; redirect with the original state. |
| `POST /oauth/token` | Exchange a bound one-use code, or refresh and rotate tokens. Accept URL-encoded form or JSON documents. |
| `GET /oauth/resource` | Require a current Bearer access token; return the demo subject and scope. |
| `GET /oauth/callback` | Explain the callback outcome; do not exchange credentials automatically. |

Pending authorizations, codes and tokens each expire after five minutes of monotonic time. Expired entries are pruned before inserting into the corresponding store and are never accepted on lookup; an idle store retains its entries until the next insertion or restart. Civil-clock adjustments do not extend their lifetime. Code exchange checks the client, exact redirect and verifier before consumption. Refresh invalidates its old refresh **and access** tokens. Token responses use `Cache-Control: no-store` and `Pragma: no-cache`. This is a development fixture, not an OpenID Connect provider or a production authorization service; do not publish it behind a reverse proxy.

`oauth-client/` is a separate real consumer of `streaky/http-client`, not a server-side mock. Its `begin`, `complete`, `refresh` and `resource` actions take an origin on the command line and exchange private handoff JSON on stdin/stdout. Its output can contain verifiers and tokens: do not log or share it.

### Owned OAuth acceptance tests

```console
python -B packages/http-server/demo/scripts/test-oauth.py
# Also exercise the existing catalog, request-context and WebSocket demo checks:
python -B packages/http-server/demo/scripts/test-oauth.py --all
```

The runner uses the installed `terrane` command (`TERRANE` may override it), builds the demo and consumer, starts owned servers on ephemeral loopback ports and shuts them down after the tests. It requires the existing demo suite's Python dependency, PyYAML. No running service, external provider, account or API key is needed.

The tests drive real consent, PKCE, denial, replay rejection, protected requests and both form/JSON refresh through the Terrane client. Deterministic server-free library fixtures remain in `packages/http-client/tests/unit`; the demo is an additional interoperability target, not a production dependency of that library.

Generic `@[body; formats = (list; 'json', 'form')]` document extraction powers the token route. Form values remain text; repeated names become ordered lists instead of silently overwriting credentials. The demo rejects duplicates as OAuth `invalid_request`. Malformed form transport returns the framework's 422 response; unsupported media types return 415.

```console
curl http://127.0.0.1:3187/
curl http://127.0.0.1:3187/about
curl http://127.0.0.1:3187/api/health
curl 'http://127.0.0.1:3187/api/items/1?detailed=true'
curl 'http://127.0.0.1:3187/api/search?term=Terrane+notebook&limit=2'
curl -H 'Content-Type: application/json' -d '{"item-id":1,"quantity":3}' http://127.0.0.1:3187/api/orders/quote
curl http://127.0.0.1:3187/api/openapi.json
curl http://127.0.0.1:3187/docs/
curl http://127.0.0.1:3187/assets/site.css
```

The initial notebook costs 1200 cents, so three cost 3600 cents. The order body is decoded into an `order-input` model; quote responses use `quote-output` and the current stored price. Invalid model bodies and malformed scalar path/query parameters return 422 before a handler runs. Handler or template-render failures return 500. Quotes are not stored; catalog changes last until the process restarts.

## Modify the in-memory catalog

Startup seeds item 1 (the notebook) and item 2 (a pencil costing 250 cents).
The API holds one `shared ref catalog-store`, backed by an ordered map keyed by item ID.
Synchronous store methods keep each read/modify/write operation together; controller copies
share that store rather than independently copying the catalog.

```console
curl -I http://127.0.0.1:3187/api/items/2
curl -i -X OPTIONS http://127.0.0.1:3187/api/items/2
curl -X PUT -H 'Content-Type: application/json' \
  -d '{"name":"Terrane pencil","price-cents":300,"in-stock":true}' \
  http://127.0.0.1:3187/api/items/2
curl -X PATCH -H 'Content-Type: application/json' \
  -d '{"price-cents":350,"in-stock":false}' http://127.0.0.1:3187/api/items/2
curl 'http://127.0.0.1:3187/api/items/2?detailed=true'
curl -H 'Content-Type: application/json' -d '{"item-id":2,"quantity":3}' \
  http://127.0.0.1:3187/api/orders/quote
curl -i -X DELETE http://127.0.0.1:3187/api/items/2
curl -i http://127.0.0.1:3187/api/items/2
```

PUT replaces all editable fields of an existing item; omitted fields reset to model defaults
(empty name, zero price, false availability). PATCH changes only non-null supplied fields;
missing or null fields are unchanged, while zero and false are real updates. It accepts a
partial JSON object, not JSON Patch or JSON Merge Patch. Both return the resulting item in
the negotiated JSON/YAML/XML format. They do not create missing items.

DELETE returns 204 without a body or content type. Deleted identifiers return 404 for reads,
writes, quotes, and repeated deletes. Restarting restores the seed data. HEAD uses the same
negotiated representation and `detailed` query option as GET, preserving its content type,
encoded content length, and `Vary: Accept` while sending no body. OPTIONS returns 204 without
a body or content type and supplies `Allow: GET, PUT, PATCH, DELETE, HEAD, OPTIONS`, even for
a missing item; it describes this route and does not implement CORS.

## Request-local contexts and response control

Both mounted classes use the `api` trait. Dispatch copies the mounted class into a fresh
invocation with `this.request` and `this.response`; both fields are `none` outside routing.
Helpers on the same invocation see the same contexts, while the explicit catalog reference
continues to share application state across requests.

`/api/items/{item-id}` registers one handler for `GET|HEAD`. The request context exposes
the actual method, original target/path, matched route, protocol, headers, cookies, and
direct/resolved client addresses. `/api/request` demonstrates that snapshot and uses the
response context to set a requested status and echo `X-Request-ID`. It does not trust
forwarding headers from arbitrary clients.

```console
curl -i -H 'X-Request-ID: example' -H 'Cookie: demo=session' \
  'http://127.0.0.1:3187/api/request?status=201'
curl -I http://127.0.0.1:3187/catalog-note
curl -i http://127.0.0.1:3187/catalog
```

The site's `GET|HEAD /catalog-note` handler uses stored representation metadata for HEAD,
returning no value without fetching or encoding its body. `/catalog` sets a 303 redirect
and `Location` without throwing an exception. Typed return values remain response bodies;
status, headers, cookies, and redirects are response-context instructions. A no-value
handler defaults to 204; ordinary typed results default to 200. Failed handlers discard
partial overrides, and finalized response contexts reject further mutation.

## WebSocket playground

Open `http://127.0.0.1:3187/websocket` (also linked from the home page).
Choose **Connect**, enter a message, and choose **Send message**. The server replies
with `echo: ` followed by exactly that text. A connection can exchange multiple
messages; **Disconnect** performs a normal close, and **Connect** starts another
session. Messages are not stored, broadcast, or interpreted as catalog mutations.

`src/main.trn` registers `/ws/echo` through the public `application.websocket` method;
`src/websocket.trn` implements the session callback using `receive` and `send-text`.
It keeps receiving after a peer `Close` event until `closed`, allowing the transport
to finish its close handshake rather than sending another close frame.
The browser uses the current host and port, selecting `ws` or `wss` from the page
scheme. This does not add TLS termination to the demo's plain TCP listener.

The playground is an AOT-rendered HTML page with a dependency-free script at
`public/assets/websocket.js`. Its session callback is separate from annotated HTTP
methods and is not included in `/api/openapi.json`. Upgrade requests still pass
through the application's normal access policies.

## Site rendering

Templates live in `templates/`, including the HTML pages, OAuth page, and their shared header and footer. The AOT `template` consumer discovers `*.html` in that directory and compiles them into the binary, so edits to template sources require rebuilding. `.html` rendering escapes values automatically; do not apply a safe filter to untrusted values. Each render uses a fresh context. No template source files or runtime template roots are needed in deployment; only public static assets must accompany the executable.

The demo currently constructs the compiled engine inside each `render-page` call and
assigns that request's title and heading. This is a simple isolation example, not a
measured engine-construction performance recommendation. Applications can instead
retain a compiled engine and pass independent context maps to `fetch-context`, as the
HTTP source consumer does. The `/api/health` load baseline does not measure these HTML
paths or establish their throughput.

Missing model fields retain their Terrane defaults; omitted `quantity` is zero. The codecs do not invent domain constraints such as positive quantities. `src/models.trn` defines the models, `src/api.trn` defines the catalog and orders routers, `src/site.trn` defines the application root and pages/static annotations, `src/websocket.trn` defines the echo session, and `src/main.trn` starts the application.

The demo's `@[doc; …]` text supplies its OpenAPI descriptions: parameter documentation describes
path/query inputs and request bodies, model documentation describes object schemas, and field
documentation describes each request/response property, including nested list items. An endpoint's
final `@returns` section describes its response independently of the operation description.
These descriptions appear in `/api/openapi.json`, which the `/docs/` viewer loads; no
separate hand-maintained schema is needed.

The selected `catalog-api` class owns the document-wide `api-documentation` annotation:
its app-authored title is **Terrane Catalog API** and its API version is **0.1.0**.
The class's Markdown documentation supplies the `/docs/` overview, including a quick-start
curl command, representation choices, and catalog conventions. Apps can instead set an
explicit annotation `description`; an empty string suppresses the overview. Only one
selected declaration may own the API information, even when several route groups are mounted.

The catalog API declares illustrative request and response examples with the
`request-example` and `response-example` annotations. The example values are JSON
source text, including scalar path/query values and model-shaped body/response objects.
They document useful calls, not validation rules. The API group enables JSON, YAML,
and XML automatic responses, defaulting to JSON; clients can choose with `Accept`.
Unsupported formats return 406 and negotiated replies vary on `Accept`. Request bodies
continue to use JSON regardless of response format. XML wraps values in a `response`
root, arrays in a wrapper with `item` children, and null with `xsi:nil="true"`.
The site's HTML/text routes use their configured content types rather than automatic serialization.
The explicit format list is the opt-in: apps that omit it keep legacy JSON-only responses
without rejecting `Accept` preferences. An explicit empty list is an error. Negotiated
validation/error replies keep their usual bodies but also vary on `Accept`.

Normal browser navigation commonly prefers XML through its `Accept` header, so opening
an API link can display XML rather than the default JSON. This is intentional negotiation,
not browser-specific behavior; request `Accept: application/json` to choose JSON explicitly.

OpenAPI descriptions preserve CommonMark formatting, so the catalog declarations include
renderable fenced curl examples alongside prose, lists, emphasis, and links. OpenAPI
documents media-specific examples according to the [rich-text formatting](https://spec.openapis.org/oas/v3.1.0.html#rich-text-formatting)
and [Media Type Object](https://spec.openapis.org/oas/v3.1.0.html#media-type-object)
contracts.

The `[consumers.http]` manifest enables the HTTP tool without a declaration list. It discovers the `@[http-application;]` root and follows its mounts, annotated handlers, and their models. The `site` root mounts `catalog-api` at `/api` and the OAuth router at `/oauth`; the catalog mounts the orders router at `/orders`, passing it the same shared store. The quote handler's local `/quote` path is therefore `/api/orders/quote`, and it inherits the catalog's response formats. Short method annotations and handler signatures supply ordinary path, query, and body bindings; the explicit path alias and OAuth body formats illustrate when annotations are still useful. `main` passes a site instance to generated `build-application` and registers the WebSocket separately. OpenAPI is at `/api/openapi.json`; site and OAuth handlers are excluded from it.

The site serves `public/docs` at `/docs` and `public/assets` at `/assets`, relative to the process working directory. Run the demo with `demo` as cwd (the Docker image uses `/app`) so these paths resolve correctly. Generated files and consumer executables live beneath `.trn` and must not be edited by hand.

The runtime uses Debian Trixie: the locally prebuilt binary requires glibc 2.38 or newer, which Debian Bookworm does not provide. Build the binary for the container's Linux architecture.

## Behavioral tests

The Python integration suites use PyYAML to parse and verify YAML response bodies.

```console
artifact=$("${TERRANE:-terrane}" build packages/http-server/demo)
python -B packages/http-server/tests/integration/test_demo.py "$artifact"
python -B packages/http-server/demo/scripts/test-oauth.py --all
python -Bu packages/http-server/tests/integration/test_consumer.py -v
python -Bu packages/http-server/tests/integration/test_class_graph.py -v
"${TERRANE:-terrane}" test packages/http-server
```

The HTTP suite starts the real built application from an isolated directory containing only copied public assets, with no template sources. It checks inferred inputs and defaults, templated pages, static assets, mounted schema paths and examples, and that catalog mutations are visible to the nested orders router. The consumer suite checks malformed declarations through the real compiler/consumer pipeline, plus throwing handlers returning success or HTTP 500 without taking down the server.
Set `TERRANE_CONSUMER_COMPILER_TIMEOUT` to override the consumer suite's per-compiler-call deadline in seconds (default: 1200).
Run the consumer and graph suites **sequentially**. They share a compiler and
native build caches; running them concurrently also makes timings hard to interpret.
With Bash, use `set -o pipefail` and pipe `2>&1 | tee test.log` rather than
`| tail` if you want to keep the complete log, watch progress, and preserve failures.
The suites keep fixture-local Terrane and Cargo artifacts under
`packages/http-server/.trn/integration-workspaces/`. Each native test application
has its own directory, so rerunning one does not replace a different app's build.
Tests still invoke the compiler; no saved binary or prior test result is taken
as proof that current sources pass. Set `TERRANE_HTTP_TEST_COLD=1` for temporary,
fresh fixture workspaces without deleting the warm ones. This does not clear the
toolchain's shared caches or rebuild the world from scratch.
The OAuth runner also builds `oauth-client/` and passes its executable to the HTTP suite. Direct invocation without `--oauth-client <artifact>` explicitly skips only the client-interoperability class; the owned OAuth runner supplies it and runs that class. Expiration boundaries are checked without wall-clock sleeps by `terrane test packages/http-server/demo --filter oauth`.

The same demo suite also upgrades a raw socket to `/ws/echo`, verifies multiple text
echoes (including Unicode and an empty message) on one connection, and checks the
peer-close reply, EOF, and continued HTTP service. It verifies that the playground
page and JavaScript asset are served with their expected media types. This requires
no additional WebSocket client library; browser controls are exercised separately.

## Docker deployment

From the repository root, build the demo executable (Terrane builds its consumer tools automatically), stage the binary inside the ignored Docker context, then build and start the Compose service:

```console
export TERRANE="$(command -v terrane)"
sh packages/http-server/demo/scripts/build-image.sh
```

*Side note: `demo/scripts/build-image.sh` exists because Terrane does not yet have an
OS package. Once OS packages are available, this build workflow will change.*

The commands above select the installed `terrane` from `PATH` through the script's `TERRANE` environment variable. The script copies the artifact path printed by `terrane build` into `demo/.docker/app`; Docker receives only that prebuilt executable and the demo's `public/` assets. Templates are compiled into the executable, so the image needs neither source templates nor a template runtime root. The image does not contain or run the Terrane compiler. Compose publishes the service on host port `3187` by default; override it with `HTTP_SERVER_PORT`, for example:

```console
HTTP_SERVER_PORT=8080 sh packages/http-server/demo/scripts/build-image.sh
```

To stop the service, run `docker compose -f packages/http-server/demo/compose.yaml down` from the repository root.
