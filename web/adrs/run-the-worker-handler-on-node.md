# Run the Worker's request handler on Node

## Decision

The container image (`Dockerfile`) has no request logic of its own. `server/node-server.ts` turns each Node request into
a Fetch `Request`, calls the default export of `src/worker.ts` and writes the `Response` back. Runtime configuration,
CLI discovery, header rules, tenant rules and the API proxy stay in `src/worker.ts`, so the Cloudflare and container
deployments cannot drift. `vite build --mode node` bundles that server and the client into `dist/node`; the default
build is still the Cloudflare one.

The Node side owns only what Cloudflare provides around the Worker:

- The static files and the `index.html` fallback. They are read into memory at startup, so a request path selects an
  entry and never reaches the filesystem. Files under `/assets/` carry a content hash and are cached permanently.
- Which paths go to the Worker. This mirrors `assets.run_worker_first` in `wrangler.jsonc`; change both together.
- The request URL. A request target that is not a path, or a `Host` that is not a host and port, gets 400, because
  either could change which route the combined URL names. The public origin comes from `APP_ORIGIN`, not from
  `X-Forwarded-*`, which any client can send.
- `TRACE` gets 405, because the Fetch API cannot represent it.

## Differences between the runtimes

- Node's `fetch` needs `duplex: "half"` to stream a request body. Workers ignore it, so the shared handler always sets it.
- Node's `fetch` decodes a compressed body but keeps the headers that described it. The server drops
  `Content-Encoding` and `Content-Length` from such a response.
- Response headers are flushed before the first body chunk, so an event stream opens before its first event.
- A closed client connection aborts the request signal, which cancels the upstream request as it does on Cloudflare.
- A response sent before the request body was fully read closes the connection, so unread bytes are not parsed as the
  next request.
- Idle connections stay open for 75 seconds, longer than the usual 60 seconds of a load balancer, so the balancer is
  the side that closes them.
- On shutdown, open streams get 8 seconds, which is inside Docker's default 10-second limit.

## HTTP upstreams

`AGENTFLOW_ALLOW_INSECURE_UPSTREAM=true` also accepts an `http://` API origin, for an API on the same private network.
The bearer token then travels unencrypted. It is off unless set to exactly `true`, and no Cloudflare deployment sets it.
