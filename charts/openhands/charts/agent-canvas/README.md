# agent-canvas

Frontend-only deployment of [OpenHands Agent
Canvas](https://github.com/OpenHands/agent-canvas).

This chart runs the pre-built static frontend bundled in the
`ghcr.io/openhands/agent-canvas` image, served by
`scripts/static-server.mjs` in `--auth-required` mode. All backend paths
(`/api`, `/sockets`, etc.) are rejected with `503` so the UI is forced
into the in-app "Manage Backends" workflow — users supply their own
agent-server URL and API key from the browser.

It is intended to be deployed as a subchart of the umbrella `openhands`
chart so the parent chart mounts the frontend under `/canvas` on the host
configured in `agent-canvas.ingress.host` (see
`templates/ingress-agent-canvas.yaml`).

## Usage as a subchart

```yaml
agent-canvas:
  enabled: true
  image:
    tag: sha-2ad6f84
  ingress:
    enabled: true
    host: app.example.com
    path: /canvas
    tls:
      enabled: true
      secretName: app-example-com-tls
  staticServer:
    basePath: /canvas
```

### Locking the UI to a single OpenHands Cloud host

Set `staticServer.lockToCloud` to pass `--lock-to-cloud <url>` to
`static-server.mjs`. The UI then locks backend setup to a single
OpenHands Cloud host (skipping the "Manage Backends" flow), e.g. for the
hosted `/canvas` deployment:

```yaml
agent-canvas:
  enabled: true
  staticServer:
    lockToCloud: https://app.all-hands.dev
    basePath: /canvas
  ingress:
    enabled: true
    host: app.all-hands.dev
    path: /canvas
    tls:
      enabled: true
      secretName: app-all-hands-dev-tls
```

Alternatively, set `staticServer.lockToCloudConfigMap` to the name of a
ConfigMap whose `AGENT_CANVAS_LOCK_TO_CLOUD` key holds the URL. The
deployment passes it as `--lock-to-cloud $(AGENT_CANVAS_LOCK_TO_CLOUD)`, and
an empty value leaves the lock off. An explicit `lockToCloud` wins. The
umbrella `openhands` chart renders such a ConfigMap with its own app URL
(`http(s)://<ingress.host>`) and sets this value, so a default install is
locked to itself. The ConfigMap value is empty (no lock) when
`agent-canvas.ingress.host` is set to a host other than the app host.

The pod reads the ConfigMap only when it starts. After an upgrade that changes
the app URL (`ingress.host` or `tls.enabled`), restart Agent Canvas so it locks
to the new URL. The `helm upgrade` output prints this warning when the URL
changes:

```bash
kubectl rollout restart deployment/agent-canvas -n <namespace>
```

#### Upgrading the `openhands` chart

The umbrella chart enables Agent Canvas by default. Set
`agent-canvas.enabled: false` to omit it. The Canvas ingress uses the main
`ingress.class` unless `ingress.className` is set here. On the app host it also
uses the main ingress annotations. The umbrella chart leaves
`staticServer.authRequired` unset, which renders without `--auth-required`.
The render fails, with a message that names the fix, when Agent Canvas has its
own `ingress.host`, no `lockToCloud`, and `staticServer.authRequired` is unset.
Set `authRequired` to `true` to keep the API key screen, or to `false` to accept
the new default.

### Serving the UI at extra paths

`staticServer.extraMounts` lists extra paths the same build is served at, next
to `basePath`. Each entry is passed to `static-server.mjs` as
`--extra-mount <path>`, and a UI opened at such a path keeps its links under
it. The list is empty by default.

```yaml
agent-canvas:
  staticServer:
    basePath: /canvas
    extraMounts:
      - /code
```

The umbrella `openhands` chart also routes each extra path on the Canvas
ingress to this service and sets `AGENT_CANVAS_EXTRA_MOUNTS` on the app, so
sign-in can return to those paths. The image must support `--extra-mount`;
an older image does not know the option and fails to start.

### Disabling telemetry

`staticServer.disableTelemetry` (default `true`) sets
`AGENT_CANVAS_DISABLE_TELEMETRY=1` on the container. `static-server.mjs`
reads it and injects `window.__AGENT_CANVAS_DO_NOT_TRACK__` so the
pre-built frontend disables all PostHog product telemetry at runtime
(including the anonymous install event). The default is off because this
chart targets self-hosted deployments. The image must include the runtime
opt-out (OpenHands/OpenHands#16908); older images ignore the variable and
keep their built-in default.

A deployment that wants telemetry on (e.g. SaaS) overrides it:

```yaml
agent-canvas:
  staticServer:
    disableTelemetry: false
```
