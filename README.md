# Terrane HTTP Server

![An application server at a transit junction connects incoming traffic to static files, an HTTP API, and WebSocket sessions.](docs/assets/http-exchange.svg)

`streaky/http-server` is a native application server for [Terrane](https://github.com/streaky/terrane). Serve typed HTTP APIs, web pages, static files, and WebSockets from the same application. Write an endpoint as a Terrane method: at build time, the HTTP tool turns its annotations, types, and documentation into a request handler and an OpenAPI 3.1 description. You don’t need a second schema or a native router in your application code.

[Try the demo](#try-the-catalog) · [Build your first server](docs/src/records/tutorials/first-server.yaml) · [Annotation guide](docs/src/records/guides/annotations.yaml) · [Full reference](docs/src/manual.yaml)

## Try the catalog

With `terrane` on your `PATH` and the `template` package checked out beside `http-server`, start here from the **http-server package root**. Run inside `demo` so its static files are available. Terrane builds the HTTP and template tools automatically.

```sh
cd demo
terrane run .
```

Open [the catalog](http://127.0.0.1:3187/) or [its interactive API reference](http://127.0.0.1:3187/docs/). From a second terminal, ask for a notebook as YAML rather than the default JSON:

```sh
curl -H 'Accept: application/yaml' 'http://127.0.0.1:3187/api/items/1?detailed=true'
```

The [catalog controller](demo/src/api.trn) is the source for those routes and for the [OpenAPI document](http://127.0.0.1:3187/api/openapi.json). The [demo walkthrough](demo/README.md) shows how to update an item, price an order, and see the effect of a change. The catalog lives in memory and resets on restart.

## Build an application

- **Describe a route beside its handler.** Bind a path, query, or body to typed parameters. Add `@[doc; …]` to describe the operation or a model field. JSON is the default; opt into response negotiation when clients should be able to choose YAML or XML. [Endpoint and model guide](docs/src/records/guides/annotations.yaml)
- **Mount only what you serve.** Combine controllers, HTML pages, and static directories. Pass an initialized controller when routes need application-owned state; publish the combined schema after mounting the groups you want. [Application routing](docs/src/records/guides/application-routing.yaml) · [YAML configuration](docs/src/records/guides/configuration.yaml)
- **Keep a connection open.** A WebSocket handler receives a Terrane session. Broadcast through bounded subscriber queues and decide whether a full queue drops the incoming message or its oldest pending message. For HTTP uploads and streamed responses, use the raw message API. [WebSockets](docs/src/records/guides/websockets.yaml) · [HTTP messages](docs/src/records/api/http-messages.yaml)

### Start from one application class

Enable the tool once in `package.toml`:

```toml
[consumers.http]
tool = "streaky/http-server::http"
```

Mark the root class `@[http-application;]` and pass its instance to the generated `build-application`. Put `@[get; '/items/{id}']` on a method and declare `id int, detailed bool = false` to bind a required path value and an optional query. A `@[mount; '/api']` method supplies another router once at startup. Its return type tells the compiler which endpoints to include. Unmounted classes stay out.

The [demo site](demo/src/site.trn) mounts the catalogue, which in turn mounts orders with the same store. The [router tests](tests/integration/test_class_graph.py) exercise a router mounted twice, typed bodies, nested models and changes on a warm build.

A nonempty `declarations` list still selects only the named declarations. Use that mode for partial or manual mounting. To migrate from the experimental `http-graph` export, switch to `http`, remove the class inventory and mark an application root. See the [annotation guide](docs/src/records/guides/annotations.yaml).

## Serve HTTPS directly

For a self-signed certificate, add the optional [`streaky/http-server-https`](https/package.toml) package alongside `streaky/http-server`. Import `self-signed-https` from `/streaky/http-server-https` and `listen-tcp` from `/core/networking`. With your existing application and shutdown callback:

```terrane
tls = self-signed-https; 'localhost'
bound = await listen-tcp; '127.0.0.1:8443'
await app.serve-listener-until; move bound, shutdown, connection-ms = 30000, tls = tls
```

Keep a copy of `tls` to read the active public-key fingerprint and rotate the generated key locally. Give clients the expected fingerprint through an independent, authenticated channel. For a certificate issued by a trusted CA, use `https-from-pem` with the chain and private key paths instead. See [Serve HTTPS directly](docs/src/records/guides/https.yaml) and the [standalone application](https/tests/integration/https-fixture/src/main.trn).

## Deploy behind a proxy

Plain HTTP is still the default and needs no TLS dependency. If a reverse proxy terminates TLS, configure header and idle timeouts there: a connection limit alone cannot prevent idle clients from occupying every slot. Forwarded identity is trusted only from an explicitly allowed direct peer. See [proxy trust and access policy](docs/src/records/guides/proxy-security.yaml) and the [listener and graceful shutdown reference](docs/src/records/api/application.yaml).

[MIT License](LICENSE)
