# OpenHands Enterprise Helm Chart

This Helm chart deploys the complete OpenHands stack, including all required dependencies. It's designed to be a one-stop solution for deploying OpenHands in a Kubernetes environment.

## Enterprise policy defaults

By default the chart hides personal LLM key editing and the Billing page, and
disables email changes. It shows the Automations page only when the app has a
service URL. Explicit `env` overrides win. See
[enterprise-defaults.md](enterprise-defaults.md) before you upgrade.

Local Automations defaults on and needs configuration before the chart can
render. See [Automations chart configuration](#automations-chart-configuration).

## Prerequisites

- Kubernetes 1.19+
- Helm 3.18.4 (CI baseline; older versions are not qualified here), or compatible Helm 4
- Ingress controller (recommended: Traefik)
- A TLS solution for certificates (recommended: cert-manager)

### Hardware prerequisites

- Profile the application's resource usage (CPU, memory) to establish the minimum required specifications for the cluster.

## Configuration

See the [values.yaml](values.yaml) file for the full list of configurable parameters.
Make sure to update all values marked with "REQUIRED" comments.

### Sandbox disruption budgets

Set `runtime-api.env.RUNTIME_PDB_MAX_UNAVAILABLE` to a nonnegative integer to
control each sandbox's PodDisruptionBudget, including warm sandboxes.
The default is `0`, which blocks voluntary eviction of single-replica sandboxes.

```yaml
runtime-api:
  env:
    RUNTIME_PDB_MAX_UNAVAILABLE: "1"
```

With `1`, node drains can evict a sandbox, interrupting running processes and
connections. A replacement pod can start when storage and scheduling constraints
permit. In-memory state does not survive eviction; local volumes can prevent
rescheduling onto another node.

It applies only to newly created budgets.

### Workspace init image

Set `runtime-api.env.RUNTIME_INIT_IMAGE` to use a mirrored BusyBox image for
PVC-backed sandbox initialization. The default is `busybox:1.36`. A full image
reference can include a tag, registry port, or `@sha256:` digest.

```yaml
runtime-api:
  env:
    RUNTIME_INIT_IMAGE: registry.example.com/mirror/busybox:1.36
    RUNTIME_IMAGE_PULL_SECRETS: sandbox-registry-secret
```

Use a BusyBox-compatible image; the init container needs its shell and filesystem
utilities. Create pull secrets in the sandbox namespace. The setting applies to
new pod templates, including warm pods and templates rebuilt on resume. Existing
pods keep their image. FUSE-backed sandboxes do not use this init container.

The runtime-api image must support `RUNTIME_INIT_IMAGE`; older images ignore the
setting. If initialization fails after an override, restore a reachable,
compatible image and recreate the affected sandbox pod.

### Sandbox pod labels and annotations

Set `runtime-api.sandboxPodLabels` and `runtime-api.sandboxPodAnnotations` to
add metadata to every sandbox pod, for example to select them in a logging or
monitoring stack.

```yaml
runtime-api:
  sandboxPodLabels:
    team: ml
    example.com/cost-center: "1234"
  sandboxPodAnnotations:
    example.com/owner: platform
```

Values are rendered as strings. runtime-api sets `runtime_id`, `session_id`,
`api_key_name` and the CRI-O user-namespace annotation itself; those keys are
ignored with a warning in the runtime-api log. Sandbox selectors, cleanup and
warm-pool claims depend on them, so they cannot be overridden. To make sandboxes
evictable during node drains, use
[sandbox disruption budgets](#sandbox-disruption-budgets) instead.

Metadata applies to sandbox pods created after the change, including warm pods
as the pool refills. Existing pods, and paused sandboxes when they resume, keep
their current metadata. Invalid label keys or values stop runtime-api and its
cleanup jobs at startup, with the offending key in the log; the previous
runtime-api pod keeps serving until the configuration is fixed.

The runtime-api image must support `RUNTIME_POD_LABELS` and
`RUNTIME_POD_ANNOTATIONS`; older images ignore them.

### License

An upcoming release will enforce the OpenHands Enterprise license through
Customer Center. Set your license now so the upgrade to that release doesn't
change anything for your users. Until then, an install without a license keeps
working, and `helm install` and `helm upgrade` print a warning.

Set the license key from Customer Center:

```yaml
license:
  key: <license-key>
```

If the install can't reach Customer Center, download an offline license file
from Customer Center and pass it instead:

```bash
helm upgrade openhands ... --set-file license.offlineLicense=<path-to-offline-license>
```

The chart stores either one in the `openhands-license` Secret. To manage the
Secret yourself, create it with a `license-key` or `offline-license` entry, set
`license.existingSecret` to its name, and restart the openhands pods after you
change it:

```bash
kubectl create secret generic my-license -n openhands \
  --from-literal=license-key=<license-key>
```

### Organization condenser defaults

Set `orgDefaults.condenser.maxTokens` to add a token-based condensation threshold for applicable OpenHands organization settings. Any positive integer is accepted. Condensation triggers on the smaller of this value and the agent LLM's effective input limit, so a value above that limit has no effect; it does not change the model context window, and event-count condensation may still occur first.

These values only take effect from the app version that reads the `OPENHANDS_ORG_DEFAULTS_CONDENSER_*` environment variables, which is tracked in [OpenHands/enterprise#337](https://github.com/OpenHands/enterprise/pull/337). The current chart `appVersion` does not include that reader, so on it these values render into the pod and do nothing.

```yaml
orgDefaults:
  condenser:
    maxTokens: 200000
    applyToExisting: true
    overwriteExisting: true
```

New applicable OpenHands org settings receive the configured value. Existing org rows are only updated when `applyToExisting: true`; existing non-null values are only replaced when `overwriteExisting: true`. Missing and JSON-null `condenser.max_tokens` values are treated as unset.

Reconciliation is triggered from the app server's startup lifespan, so it runs once per `saas_server` worker process every time one starts, and it stays armed for as long as these values remain in the release. The maintenance CronJobs that share this env block never trigger it, because they run standalone `python -m` entrypoints that do not start the app. A concurrent database lock serializes overlapping runs, so repeated runs converge on the same result rather than conflicting.

The practical consequence is that this is not a rollout-scoped, one-time operation. If `overwriteExisting: true` stays in a site values file, a pod restart, rollout, HPA scale-up, or node eviction re-applies it and overwrites org-admin UI changes made since the last start. Remove `applyToExisting`/`overwriteExisting` once the rollout completes. Then remove `orgDefaults.condenser.maxTokens` as well if you want to stop future defaulting and reconciliation.

`overwriteExisting: true` is destructive for prior org-level `max_tokens` values. Take a database backup before enabling it. Removing `orgDefaults.condenser.maxTokens` later does not restore previous org-specific values; restore from backup or run corrective SQL if rollback is required.

### Email (Resend)

To enable organization invitation emails via Resend, set `resend.enabled: true` and create a Kubernetes secret named `resend-api-key` with key `resend-api-key` containing your Resend API key. The secret name can be overridden with `resend.auth.existingSecret`.

### Laminar ClickHouse diagnostics

When Laminar analytics is enabled, the chart applies bounded retention to
high-volume ClickHouse diagnostic tables such as `system.trace_log`. Replicated
installs expose this as **Analytics Configuration → ClickHouse Diagnostic Log
Retention**, defaulting to 3 days. See
[ClickHouse diagnostic log retention](../../docs/clickhouse-diagnostic-log-retention.md)
for cleanup commands and support-bundle details.

### GitLab HTTPS relay

Off by default. With `global.gitlabRelay.enabled: true`, the chart runs a
dedicated relay Deployment (`openhands-gitlab-relay`) from the Enterprise image
with `python -m server.gitlab_relay`. Sandboxes reach it directly over TLS
through a ClusterIP Service on port 443, so the relay sees each sandbox's own
pod IP. No Ingress routes to it. See `examples/gitlab-relay.yaml`.

What the chart renders:

- The relay Deployment. It terminates TLS with an existing `kubernetes.io/tls`
  Secret (`global.gitlabRelay.tls.existingSecret`), mounted read-only on the
  relay pods only. It inherits only the app env listed in
  `global.gitlabRelay.inheritedEnv` plus `GITLAB_RELAY_*`, `RUNTIME`, the
  app's native OAuth flags, `SANDBOX_REMOTE_RUNTIME_API_URL`, and
  `SANDBOX_API_KEY` from the existing
  `sandbox-api-key` Secret (for pod identity calls to runtime-api; rendering
  fails if that key would be a literal or would reach sandbox env), runs no migrations,
  init containers or periodic jobs, and mounts no Kubernetes API token.
  `/health` (HTTPS) is its liveness probe. The chart sets the listener
  settings (`GITLAB_RELAY_LISTEN_HOST=0.0.0.0`, `GITLAB_RELAY_LISTEN_PORT=8443`,
  `GITLAB_RELAY_TLS_CERT_FILE`, `GITLAB_RELAY_TLS_KEY_FILE` from the mounted
  Secret) once, in step with the container port, probes, Service and
  NetworkPolicies; rendering fails if `env` sets any of them.
- `GITLAB_RELAY_ENABLED`, `GITLAB_RELAY_BASE_URL`,
  `GITLAB_RELAY_DIRECT_LISTENER=true` and, when listed,
  `GITLAB_RELAY_ENFORCED_ORG_IDS` on the web/API pods and the relay. Each
  `global.gitlabRelay.enforcedOrgIds` entry must be an organization UUID in
  canonical `8-4-4-4-12` form or exactly `*` (every organization); the app
  would treat any other entry as `*`, so rendering fails on it, and on
  `env.GITLAB_RELAY_ENFORCED_ORG_IDS`, which would replace the validated list.
- A NetworkPolicy that admits only sandbox pods
  (`global.gitlabRelay.sandboxPodSelector` in the sandbox namespace) on the
  listener port, and an egress rule to the relay in the sandbox policy when
  `sandboxNetworkPolicy.enabled` is true.
- When the sandbox env (`global.agentServerEnv`) sets a forward proxy, the
  exact relay hostname appended to its `NO_PROXY` (existing entries kept), on
  the app's `OH_AGENT_SERVER_ENV` and the warm-runtime env alike.

Rendering fails unless GitLab is enabled, runtime-api runs in this cluster with
`runtime-api.podIdentity.enabled`, `baseUrl` is the relay Service's in-cluster
HTTPS URL ending in `/api/git-relay/gitlab`, the TLS Secret is named, and
sandboxes mount a CA bundle (`runtime-api.env.ADDITIONAL_CONFIGMAPS`, from a
ConfigMap that must exist in the sandbox namespace) whose file
`global.gitlabRelay.sandboxCAFile` names by absolute path. The app receives
that path as `GITLAB_RELAY_SANDBOX_CA_FILE`, and each brokered sandbox sets it
as `http.<relay repository URL>.sslCAInfo` before its first clone, fetch or
push (again on owner resume). Only git traffic to the relay uses that CA;
other remotes keep their default trust.

Upgrading a relay configuration that set `global.agentServerEnv.GIT_SSL_CAINFO`:
set `global.gitlabRelay.sandboxCAFile` to the same path, then remove
`GIT_SSL_CAINFO`. Git lets `GIT_SSL_CAINFO` override the scoped setting, so
rendering fails when an effective sandbox `GIT_SSL_CAINFO` differs from the
effective relay CA (`env.GITLAB_RELAY_SANDBOX_CA_FILE` when set, otherwise
`sandboxCAFile`; it must be a literal absolute path). Two values are checked:
the app's sandbox env after its merge (`env.OH_AGENT_SERVER_ENV` <
`global.agentServerEnv` < `agentServerEnv`), so a shadowed value is ignored;
and `global.agentServerEnv`, which runtime-api copies into the warm-runtime env
even where `agentServerEnv` shadows it for the app.

Operator override: setting `GIT_SSL_CAINFO` to the same path as the relay CA
is accepted, and makes git use that bundle for every HTTPS remote in sandboxes,
not only the relay. With the relay disabled, `GIT_SSL_CAINFO` is not checked.

The relay uses the app's effective `RUNTIME=remote` and requires native
OAuth. The chart defaults to `env.ENABLE_OAUTH_V2_LOGIN: "true"`.
`env.OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_OAUTH_V2_LOGIN` takes precedence
when set. If your deployment overrides native OAuth to off, enable native
OAuth and verify sign-in before enabling the relay.

Runtime API checks the Pod → ReplicaSet → Deployment ownership chain. In
addition to its existing Pod and Deployment reads, its service account needs
`get` on `apps/replicasets` in the sandbox namespace. Use one of these options:

- With `runtime-api.serviceAccount.createRBAC=true`, the chart includes the
  ReplicaSet read when `runtime-api.podIdentity.enabled=true`.
- With `runtime-api.serviceAccount.createRBAC=false`, set
  `runtime-api.podIdentity.createNamespacedReplicaSetRBAC=true` to let Helm
  create only the get-only Role and RoleBinding for the existing Runtime API
  service account. The Role and RoleBinding live in the effective
  sandbox namespace, and the subject lives in the release namespace.
- If you manage the Role and RoleBinding outside Helm, keep
  `createNamespacedReplicaSetRBAC` off. Grant the Runtime API service account
  in the release namespace `get` on `apps/replicasets` in each sandbox
  namespace it manages. The relay and sandbox pods do not need this permission.

The effective sandbox namespace is `runtime-api.env.K8S_NAMESPACE`, then
`runtime-api.sandbox_namespace`, then the release namespace.

To use an existing CA ConfigMap in the release namespace, set
`caBundle.enabled=true` and `caBundle.createTrustManagerBundle=false`.
The app and relay mount the ConfigMap specified by `caBundle.name` and
`caBundle.key`. Provision the sandbox CA ConfigMap in the sandbox namespace
and mount it through `runtime-api.env.ADDITIONAL_CONFIGMAPS`.

Check on the live cluster: the relay sees sandbox pod IPs as the peer (no
service mesh sidecar, SNAT or proxy on the path), the network plugin enforces
NetworkPolicy, and no other NetworkPolicy that selects the relay pods allows
more. NetworkPolicies add up, so this chart's policy cannot narrow another
one. Restart the relay Deployment after rotating its TLS Secret.

### TLS and Certificate Configuration

The chart supports two methods for TLS configuration:

1. **Standard TLS**: Enable with `tls.enabled: true`. This uses a certificate with the name format `app-all-hands-{env}-tls`.

2. **Wildcard Certificate**: Enable with `certificate.enabled: true`. This creates a cert-manager Certificate resource that can use a wildcard domain (e.g., `*.prod-runtime.all-hands.dev`). This is particularly useful for runtime environments where you need a wildcard certificate.

3. **TLSStore for Traefik**: Enable with `tlsStore.enabled: true`. This creates a Traefik TLSStore resource that configures the default certificate for Traefik to use. When combined with a wildcard certificate, this allows Traefik to use the wildcard certificate for all TLS connections.

For runtime environments, see the [values.runtime-example.yaml](values.runtime-example.yaml) file for an example configuration using a wildcard certificate and TLSStore.

An [example-values.yaml](example-values.yaml) file is also provided as a starting point
for your own configuration. This example file contains the minimum set of values you need
to override when deploying the chart with the default included services
(without using external data stores). Remember to update the domain names and other
environment-specific values in the example file before using it.

## Installation

### Initial setup

#### 1. Create the openhands namespace

If you want to use a different namespace, you'll need to change the `-n` option
in all the commands below.

```bash
kubectl create namespace openhands
```

#### 2. Create a secret for your LLM

We'll assume Anthropic here, but you can set any env vars you'll need to connect to your LLM,
including e.g. OpenAPI keys, or AWS keys for Bedrock models. You can use any env var names
you want--we'll reference them again below in our LiteLLM setup.

```bash
kubectl create secret generic litellm-env-secrets -n openhands \
    --from-literal=ANTHROPIC_API_KEY=<your-anthropic-api-key>
```

#### 3. Create required secrets

There are several databases and other services that need a secret or admin password to function.
We'll create a single `$GLOBAL_SECRET` to drive all of these, but we recommend using
[SOPS](https://github.com/getsops/sops) or another solution for managing Kubernetes secrets long-term.

If you are using your own LiteLLM instance, see the NOTE.

```bash

export GLOBAL_SECRET=`head /dev/urandom | tr -dc A-Za-z0-9 | head -c 32`

kubectl create secret generic jwt-secret -n openhands --from-literal=jwt-secret=$GLOBAL_SECRET

kubectl create secret generic keycloak-realm -n openhands \
  --from-literal=realm-name=allhands \
  --from-literal=server-url=http://keycloak \
  --from-literal=client-id=allhands \
  --from-literal=client-secret=$GLOBAL_SECRET \
  --from-literal=smtp-password=

kubectl create secret generic keycloak-admin -n openhands \
  --from-literal=admin-password=$GLOBAL_SECRET

kubectl create secret generic postgres-password -n openhands \
  --from-literal=username=postgres \
  --from-literal=password=$GLOBAL_SECRET \
  --from-literal=postgres-password=$GLOBAL_SECRET

kubectl create secret generic redis -n openhands \
  --from-literal=redis-password=$GLOBAL_SECRET

# NOTE: if you are using your own LiteLLM instance, then change $GLOBAL_SECRET to your LiteLLM API Key
kubectl create secret generic lite-llm-api-key -n openhands \
  --from-literal=lite-llm-api-key=$GLOBAL_SECRET

kubectl create secret generic admin-password -n openhands \
  --from-literal=admin-password=$GLOBAL_SECRET

# NOTE: these need to be the same value
# TODO: merge these two secrets
kubectl create secret generic default-api-key -n openhands \
  --from-literal=default-api-key=$GLOBAL_SECRET
kubectl create secret generic sandbox-api-key -n openhands \
  --from-literal=sandbox-api-key=$GLOBAL_SECRET
```

You should now have these secrets in the openhands namespace:

```bash
kubectl get secret -n openhands

NAME                  TYPE     DATA   AGE
default-api-key       Opaque   1      7s
jwt-secret            Opaque   1      44s
lite-llm-api-key      Opaque   1      28s
litellm-env-secrets   Opaque   1      2m8s
postgres-password     Opaque   3      39s
redis                 Opaque   1      35s
sandbox-api-key       Opaque   1      3s
```

#### 4. Create a helm values file

Copy the example-values.yaml file to a file name of your choice. For the purposes of this document we will call this file `site-values.yaml`

We will update this file in the following sections and there will likely be customizations for your environment (see comments in the file for more information on common changes).

### Enabling IDP Authentication

You'll need to set up GitHub, GitLab, and/or BitBucket as an auth provider. We're working on email-based
authentication as well.

#### GitHub

1. Create a GitHub App:

   - Go to your GitHub organization settings or personal settings.
   - Navigate to "Developer settings" > "GitHub Apps" > "New GitHub App".
   - In the "GitHub App name" field, enter a descriptive name (e.g., Openhands app).
   - Add your "Homepage URL" `https://openhands.example.com`.
   - Add the "Callback URL" `https://auth.openhands.example.com/realms/allhands/broker/github/endpoint`.
   - In "Permissions":

     - Open "Account permissions" and select "Access: Read-only" to "Email addresses".
     - In "Repository permissions" add "Access: Read and Write" to:

      - Actions
      - Contents
      - Commit Statuses
      - Issues
      - Pull Requests
      - Workflows

   - If you want to get webhooks:

     - Generate a webhook secret `export WEBHOOK_SECRET=head /dev/urandom | tr -dc A-Za-z0-9 | head -c 32`.
     - Check the "Active" checkbox.
     - Set the "Webhook URL" `https://openhands.example.com/integration/github/events`.
     - Go to "Permissions", click in "Organization permissions" and add "Access: Read-only" to "Events". Click in "Repository permissions" and add "Access: Read and Write" to "Webhooks".
     - Set the "Secret" to `$WEBHOOK_SECRET`.

   - Create the App.
   - Generate a private key which will download a private key file.
   - Note the App ID, Client ID, and Client Secret provided by GitHub. Remember to save the Client Secret and your private key, because it is only displayed once.

2. Create a GitHub App secret with the following structure:
   This secret contains the GitHub App configuration information from your GitHub account.
   You can create it using kubectl:

   ```bash
   kubectl create secret generic github-app -n openhands \
     --from-literal=app-id=<your-github-app-id> \
     --from-literal=webhook-secret=$WEBHOOK_SECRET \
     --from-literal=client-id=<your-github-client-id> \
     --from-literal=client-secret=<your-github-client-secret> \
     --from-file=private-key=<path-to-your-private-key-file>
   ```

3. Update site-values.yaml file:

   ```yaml
   github:
     # Set this to true if you are using GitHub as your identity provider
     enabled: true
   ```

#### GitLab

1. Create a GitLab Application:

   - Go to your GitLab Group.
   - Navigate to "Settings" > "Applications"
   - Set the "Redirect URI" to `https://auth.openhands.example.com/realms/openhands/broker/gitlab/endpoint`
   - Select the following scopes: api, read_user, write_repository, openid, email, profile
   - Note the Client ID and Client Secret provided by GitLab

   - If you want to get webhooks:

     - Generate a webhook secret `export GITLAB_WEBHOOK_SECRET=head /dev/urandom | tr -dc A-Za-z0-9 | head -c 32`.
     - You'll need to manually configure webhooks after deployment (see webhook setup section below).

2. Create a GitLab App secret:

   ```bash
   kubectl create secret generic gitlab-app -n openhands \
     --from-literal=client-id=<your-gitlab-client-id> \
     --from-literal=client-secret=<your-gitlab-client-secret> \
     --from-literal=webhook-secret=$GITLAB_WEBHOOK_SECRET
   ```

3. Update site-values.yaml file:

   ```yaml
   gitlab:
     # Set this to true if you are using GitLab as your identity provider
     enabled: true
   ```

#### BitBucket

1. Create a BitBucket OAuth Consumer:

   - Go to your Workspace Settings.
   - Select "OAuth consumers" in the left pane
   - Set the "Callback URL" to `https://auth.openhands.example.com/realms/openhands/broker/bitbucket/endpoint`
   - Select the following permissions: account:read, workspace:read, projects:write, repositories:write, pullrequests:write, issues:write, snippets:read, pipelines:read
   - Note the Client ID and Client Secret provided by BitBucket

2. Create a BitBucket App secret:

   ```bash
   kubectl create secret generic bitbucket-app -n openhands \
     --from-literal=client-id=<your-bitbucket-client-id> \
     --from-literal=client-secret=<your-bitbucket-client-secret> \
   ```

3. Update site-values.yaml file:

   ```yaml
   bitbucket:
     # Set this to true if you are using BitBucket as your identity provider
     enabled: true
   ```

When the chart is deployed, a job will run to configure the Keycloak realm with the identity provider credentials you provided.

#### Bitbucket Data Center

Bitbucket Data Center is the self-hosted version of Bitbucket. The setup is different from the cloud version. 

1. Create a Bitbucket Data Center Application Link:

   - Follow the instructions in Bitbucket Data Center to create an [OAuth2 Application Link](https://confluence.atlassian.com/enterprise/link-to-atlassian-products-using-oauth-2-0-1688928427.html)
   - Grant **Repository: Admin** scope. (Admin is required so OpenHands can manage the per-repo webhook via Bitbucket's REST API; it implies Repository: Write.)
   - Set the application URL to `https://auth.openhands.example.com/realms/openhands/broker/bitbucket_data_center
   - Note the Client ID and Client Secret provided by Bitbucket Data Center

2. Create a Bitbucket Data Center App secret:

   ```bash
   kubectl create secret generic bitbucket-data-center-app -n openhands \
     --from-literal=client-id=<your-client-id> \
     --from-literal=client-secret=<your-client-secret> \
   ```

3. Update site-values.yaml file:

   ```yaml
   bitbucketDataCenter:
     # Set this to true if you are using Bitbucket Data Center as your identity provider
     enabled: true
     host: <your-bitbucket-data-center-host>
   ```

#### Enterprise SSO (SAML)

Enterprise SSO signs users in with a corporate SAML identity provider through the bundled Keycloak.

1. Register Keycloak with your identity provider using these SAML values:

   - ACS URL `https://auth.openhands.example.com/realms/allhands/broker/enterprise_sso/endpoint`
   - Entity ID `https://auth.openhands.example.com/realms/allhands`

2. Update site-values.yaml file:

   ```yaml
   enterpriseSSO:
     enabled: true
     displayName: "Company SSO"          # optional, defaults to "Company SSO"
     idpMetadataUrl: "https://idp.example.com/saml/metadata"
   # When idpMetadataUrl is provided, the chart automatically creates and keeps updated the
   # enterprise_sso SAML identity provider in the bundled Keycloak on every pod start.
   # The managed provider validates SAML signatures, marks the imported IdP email verified,
   # and stores an ownership marker in Keycloak. Turning enabled off disables only
   # a provider with that marker, even if idpMetadataUrl is cleared in the same rollout.
   # Leave idpMetadataUrl empty to configure the provider manually in the Keycloak admin
   # console instead; the chart does not disable providers without its ownership marker.
   ```

   For manual setup, also add this identity-provider mapper to `enterprise_sso`:

   - Name: `identity-provider`
   - Mapper type: `hardcoded-attribute-idp-mapper`
   - Attribute: `identity_provider`
   - Value: `enterprise_sso:saml`
   - Sync mode: `FORCE`

   Configure the IdP to send attributes named exactly `email`, `firstName`, and
   `lastName` (case-sensitive). With a persistent NameID, these attributes populate
   the new user's email and names. Entra/ADFS default claim URIs need explicit
   remapping. Attribute NameFormat does not change matching by attribute name.

   The chart manages `openhands-profile-email`, `openhands-profile-firstName`,
   and `openhands-profile-lastName` using `saml-user-attribute-idp-mapper` with
   `attribute.name` and `user.attribute` set to the corresponding attribute,
   `attribute.name.format: ATTRIBUTE_FORMAT_UNSPECIFIED`, and `syncMode: IMPORT`.
   Add these mappers too when setting up the provider manually. Chart-managed
   mapper edits are overwritten on startup; use distinct names for custom mappers
   and avoid multiple conflicting importers for the same user field.

   IMPORT fills profiles only for new users. It does not backfill existing accounts
   or synchronize later IdP email/name changes. The provider's `trustEmail: true`
   marks an imported email verified. This chart does not change the
   first-broker-login flow; whether a verified imported email links to an
   existing account depends on that flow and is untested. Preserve ownership
   verification and test existing-email collisions and application
   organization/invitation policies.

### LiteLLM configuration

> [!IMPORTANT]
> We recommend using the provided LiteLLM instance rather than bringing your
> own. The provided LiteLLM instance uses an admin key for automated user
> management, which is the most extensively tested scenario. Our automation
> relies on this admin key to create and delete users automatically.

#### Configure LiteLLM Models

You'll need to set your model list for LiteLLM, using the LLM secrets you set above:

```yaml
litellm-helm:
  proxy_config:
    model_list:
      - model_name: "prod/claude-sonnet-4-20250514"
        litellm_params:
          model: "anthropic/claude-sonnet-4-20250514"
          api_key: os.environ/ANTHROPIC_API_KEY
```

You will also need to set the default LLM model to use in your site-values.yaml. Find the "env:" section in your site-values.yaml and uncomment the LITELLM_DEFAULT_MODEL. Set "your-model" to one of the models you configured:

```yaml
env:
  # replace <your-model> with your LLM model and uncomment this variable
  LITELLM_DEFAULT_MODEL: "litellm_proxy/<your-model>"
```

#### Forward client headers to LLM providers

By default, the bundled LiteLLM proxy does not forward arbitrary client request headers to upstream LLM providers. If you trust callers and need provider-visible custom headers, enable LiteLLM's client header forwarding explicitly:

```yaml
litellm-helm:
  proxy_config:
    general_settings:
      forward_client_headers_to_llm_api: true
```

This forwards LiteLLM-supported client headers such as `x-*` request headers and `anthropic-beta`. Leave this disabled unless you specifically need it.

#### LiteLLM Team Configuration

To use an existing team, provide the team ID.

If you do not set a team ID, a new team with ID `openhands` will be created. If the team ID you provide doesn't
already exist, a new team with that ID will be created.

```yaml
litellm:
  teamId: "<TEAM_ID>"
```

### Install OpenHands

Now we can install the helm chart.

```bash
helm dependency update
helm upgrade --install openhands --namespace openhands oci://ghcr.io/openhands/helm-charts/openhands -f site-values.yaml
```

### Verify your Setup

After installation, you should be able to see OpenHands running with:

```bash
kubectl port-forward svc/openhands-service 3000:3000 -n openhands
```

If you visit `http://localhost:3000` you should see the login screen!

But we're not done yet...

## Setting up DNS and Ingress

We recommend traefik as an ingress controller. If you're not using traefik,
you can set ingress.class in the objects below.

You'll also need to point your DNS records to the ingress controller's IP address.
In this example, we'll use `openhands.example.com` as the base domain.

First, set up a CNAME record pointing `*.openhands.example.com` to your ingress
controller's IP address.

Next, enable ingress in site-values.yaml:

```yaml
ingress:
  enabled: true
  host: openhands.example.com
keycloak:
  url: https://auth.openhands.example.com
  ingress:
    enabled: true
    hostname: auth.openhands.example.com
runtime-api:
  ingress:
    enabled: true
    hostname: runtimes.openhands.example.com
litellm-helm:
  ingress:
    enabled: true
    hosts:
      - host: llm-proxy.example.com
        paths:
          - path: /
            pathType: Prefix
```

Upgrade the release:

```bash
helm upgrade --install openhands --namespace openhands oci://ghcr.io/openhands/helm-charts/openhands -f site-values.yaml
```

## Setting Up Webhooks for Issue and PR Integration

After deploying OpenHands, you can configure webhooks to enable automatic responses to GitHub issues/PRs and GitLab issues/merge requests. This allows users to mention `@openhands` in issues and get automated assistance.

### GitHub Webhooks

GitHub webhooks are automatically configured when you create the GitHub App with the webhook settings above. The webhook will be installed on repositories when users authenticate and grant access.

### GitLab Webhooks

GitLab webhooks require manual configuration after deployment. Follow these steps:

#### Prerequisites

1. **Admin Access**: You must have Maintainer or Owner permissions on GitLab projects or groups
2. **Authentication**: Users must authenticate with GitLab through OpenHands first
3. **Webhook Secret**: The `GITLAB_WEBHOOK_SECRET` created during GitLab app setup

#### Manual Webhook Installation

**Option 1: Using the Webhook Installation Script**

1. Access the OpenHands pod:
   ```bash
   kubectl exec -it deployment/openhands-service -n openhands -- /bin/bash
   ```

2. Run the webhook installer:
   ```bash
   cd /app && python enterprise/sync/install_gitlab_webhooks.py
   ```

   This script will:
   - Find all GitLab repositories and groups where users have admin access
   - Check if webhooks already exist
   - Install webhooks with the correct configuration
   - Store webhook details in the database

3. Set up a cron job for ongoing webhook management:
   ```bash
   kubectl create configmap gitlab-webhook-cron -n openhands --from-literal=script='#!/bin/bash
   cd /app && python enterprise/sync/install_gitlab_webhooks.py'
   
   # Create a CronJob to run the webhook installer every hour
   kubectl apply -f - <<EOF
   apiVersion: batch/v1
   kind: CronJob
   metadata:
     name: gitlab-webhook-installer
     namespace: openhands
   spec:
     schedule: "0 * * * *"  # Run every hour
     jobTemplate:
       spec:
         template:
           spec:
             containers:
             - name: webhook-installer
               image: <your-openhands-image>
               command: ["/bin/bash"]
               args: ["-c", "cd /app && python enterprise/sync/install_gitlab_webhooks.py"]
               env:
               # Add necessary environment variables from your main deployment
               - name: WEB_HOST
                 value: "openhands.example.com"
               # Add other required env vars...
             restartPolicy: OnFailure
   EOF
   ```

**Option 2: Manual Webhook Configuration**

If the automated script doesn't work, you can manually create webhooks:

1. **For each GitLab project or group:**
   - Navigate to **Settings** → **Webhooks**
   - Click **Add new webhook**

2. **Configure the webhook:**
   - **URL**: `https://openhands.example.com/integration/gitlab/events`
   - **Secret token**: Use the `$GITLAB_WEBHOOK_SECRET` value
   - **Trigger events**: Select these events:
     - Issues events
     - Confidential issues events
     - Merge requests events
     - Note events (comments)
     - Confidential note events
     - Job events
     - Pipeline events
   - **Enable SSL verification**: Yes

3. **Test the webhook:**
   - Click **Test** → **Issues events** to verify the webhook is working
   - Check the OpenHands logs for webhook receipt confirmation

#### Webhook Configuration Details

The webhook system uses these technical specifications:

- **Webhook Name**: "OpenHands Resolver"
- **Description**: "Cloud OpenHands Resolver"
- **URL Pattern**: `https://{your-domain}/integration/gitlab/events`
- **Content Type**: application/json
- **SSL Verification**: Enabled
- **Events**: `note_events`, `merge_requests_events`, `confidential_issues_events`, `issues_events`, `confidential_note_events`, `job_events`, `pipeline_events`

#### Troubleshooting Webhooks

**Webhooks not being created:**
- Ensure you have Maintainer or Owner permissions on the GitLab project/group
- Check that users have authenticated with GitLab through OpenHands
- Verify the OpenHands service can access GitLab API

**Webhook events not being processed:**
- Check webhook URL matches your OpenHands domain
- Verify webhook secret matches the configured `GITLAB_WEBHOOK_SECRET`
- Ensure all required events are enabled
- Check OpenHands logs for webhook processing errors

**For debugging:**
- Check the `gitlab_webhook` database table for webhook status
- Review OpenHands service logs: `kubectl logs deployment/openhands-service -n openhands`
- Test webhook delivery in GitLab's webhook settings

## Hardening

The above configuration should work well for a POC. However, it uses several in-cluster databases,
which creates risk of data loss.

We recommend at minimum setting up a more permanent Postgres and S3-compatible file store, e.g.
using AWS RDS and AWS S3.

### Bring Your Own PostgreSQL

To use an external PostgreSQL database instead of deploying one with the chart:

1. Disable the included PostgreSQL:

   ```yaml
   postgresql:
     enabled: false
   ```

2. Configure the external database connection:

   ```yaml
   externalDatabase:
     host: your-postgresql-host
     port: 5432
     database: openhands
     existingSecret: postgres-password
   # Make sure the secret exists with the correct credentials
   # kubectl create secret generic postgres-password \
   #   --from-literal=username=<your-db-username> \
   #   --from-literal=password=<your-db-password>
   ```

3. Update the Keycloak, LiteLLM, and runtime-api configurations to use the external database:

   ```yaml
   keycloak:
     externalDatabase:
       host: your-postgresql-host
       port: 5432
       existingSecret: postgres-password

   litellm-helm:
     db:
       deployStandalone: false
       useExisting: true
       database: litellm
       endpoint: your-postgresql-host
       secret:
         name: postgres-password

   runtime-api:
     postgresql:
       auth:
         existingSecret: postgres-password
     env:
       DB_HOST: your-postgresql-host
       DB_USER: your-db-username
       DB_NAME: runtime_api_db
   ```

### Upgrading Bundled MinIO

The first upgrade that sets `GOMAXPROCS` replaces the bundled MinIO pod.
If `minio.persistence.enabled` is `false`, Kubernetes deletes the stored objects
with the old pod. Back up any objects you need to keep before upgrading.
Replicated installs use a persistent volume claim for MinIO.

If the effective `GOMAXPROCS` is 202 or higher, the chart sets
`MINIO_API_TRANSITION_WORKERS` to the minimum that MinIO accepts.
To keep a higher worker count, set `minio.environment.MINIO_API_TRANSITION_WORKERS`
in your values.

### Bring Your Own S3-Compatible Storage

To use an external S3 (or S3-compatible) store instead of the bundled MinIO,
disable the bundled MinIO and configure the connection:

```yaml
minio:
  enabled: false            # stops deploying the in-cluster MinIO
filestore:
  type: s3
  bucket: your-bucket-name
  region: your-s3-region
  # endpoint: https://your-s3-endpoint   # only for S3-compatible stores (MinIO/R2/…); omit for AWS S3
  #                                      # TLS is inferred from the URL scheme
  existingSecret: s3-credentials         # omit to use IRSA / Pod Identity instead
```

Create the credentials secret (keys match the AWS SDK env var names):

```bash
kubectl create secret generic s3-credentials -n openhands \
  --from-literal=AWS_ACCESS_KEY_ID=<your-access-key-id> \
  --from-literal=AWS_SECRET_ACCESS_KEY=<your-secret-access-key>
```

For AWS S3 on EKS you can skip the secret entirely and use a pod-level AWS
identity: omit `existingSecret` and grant the app ServiceAccount an IAM role
(via IRSA or EKS Pod Identity) with access to the bucket. Keep `region` set.

### Bring Your Own Redis

To use an external Redis instance:

1. Disable the included Redis:

   ```yaml
   redis:
     enabled: false
   ```

2. Configure the external Redis connection:

   ```yaml
   externalRedis:
     host: your-redis-host
     port: 6379
     existingSecret: redis
   # Make sure the secret exists with the correct credentials
   # kubectl create secret generic redis \
   #   --from-literal=redis-password=<your-redis-password>
   ```

### Switching the Bundled Cache to Valkey

The bundled cache is Redis by default. Bitnami's license change froze the free
Redis chart and images, so they receive no further CVE patches, and the
replacement is the official Valkey chart. It ships with this chart but is off
until you turn it on.

Cut over by disabling Redis and enabling Valkey in the same upgrade:

```yaml
redis:
  enabled: false
valkey:
  enabled: true
```

Redis remains the active cache while both are enabled, so enabling Valkey on its
own deploys it without moving anything.

The cache is discarded at cutover. Conversations continue, and sign-in sessions
are unaffected because they do not live in the cache. Rate limiting briefly
allows requests it would otherwise have counted.

**Nothing else changes.** The app still reads `REDIS_HOST`, `REDIS_PORT` and
`REDIS_PASSWORD`, and the password still comes from the existing `redis` Secret's
`redis-password` key, so no secret has to be created before upgrading or kept in
order to revert. To revert, restore the two values above.

If you pin cache resources or persistence, translate the keys you set — a
leftover `redis:` block is not read once Redis is disabled, and its sizing will
not be applied:

| Redis key | Valkey key |
|---|---|
| `redis.master.resources` | `valkey.resources` |
| `redis.master.persistence.enabled` | `valkey.dataStorage.enabled` |
| `redis.replica.replicaCount: 0` | `valkey.replica.enabled: false` |
| `redis.auth.existingSecret` | `valkey.auth.usersExistingSecret` |

### Storage Class Configuration

By default, the chart expects a storage class named `standard-rwo`. If you're using EKS, which typically has a `gp2` storage class, you can configure the chart to use it instead:

```yaml
runtime-api:
  env:
    STORAGE_CLASS: "gp2" # Replace with your cluster's storage class name
```

Alternatively, you can create a storage class named `standard-rwo` that uses your cloud provider's block storage:

```bash
# For AWS EKS
kubectl apply -f - <<EOF
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: standard-rwo
provisioner: kubernetes.io/aws-ebs
parameters:
  type: gp2
volumeBindingMode: WaitForFirstConsumer
EOF

# For GKE
kubectl apply -f - <<EOF
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: standard-rwo
provisioner: pd.csi.storage.gke.io
parameters:
  type: pd-standard
volumeBindingMode: WaitForFirstConsumer
EOF
```

### VolumeSnapshotClass Configuration (Optional)

To enable PVC snapshots for cost optimization (snapshotting paused runtime PVCs instead of keeping them active), you need to create a VolumeSnapshotClass. This is optional but recommended for production deployments to reduce storage costs.

```bash
# For AWS EKS
kubectl apply -f - <<EOF
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshotClass
metadata:
  name: ebs-snapshot-class
driver: ebs.csi.aws.com
deletionPolicy: Delete
EOF

# For GKE
kubectl apply -f - <<EOF
apiVersion: snapshot.storage.k8s.io/v1
kind: VolumeSnapshotClass
metadata:
  name: pd-snapshot-class
driver: pd.csi.storage.gke.io
deletionPolicy: Delete
parameters:
  storage-locations: us-central1  # Replace with your cluster's region
EOF
```

Then configure the runtime-api to use the snapshot class:

```yaml
runtime-api:
  env:
    VOLUME_SNAPSHOT_CLASS: "pd-snapshot-class"  # or "ebs-snapshot-class" for AWS
```

> **Note:** The VolumeSnapshot CRDs must be installed in your cluster. Most managed Kubernetes services (GKE, EKS) include these by default. If not, see the [Kubernetes VolumeSnapshot documentation](https://kubernetes.io/docs/concepts/storage/volume-snapshots/).

### Sandbox Network Isolation

We recommend restricting sandbox network access with the chart's sandbox egress NetworkPolicy. With
the policy enabled, sandboxes can reach the internet, cluster DNS, your ingress controller, and the
bundled LiteLLM and Laminar. They can't reach node, pod, or VPC-internal addresses, which include
the kubelet, cloud metadata servers, other sandboxes, the application's databases, and the
Kubernetes API server when its endpoint is private. Some network plugins, including the VPC CNI on
EKS, always allow a pod to reach the node it runs on, so on those clusters sandboxes can still reach
their own node. The policy selects only sandbox pods in runtime-api's sandbox namespace
(`runtime-api.sandbox_namespace`), so the other pods in that namespace are unaffected.

The policy requires a network plugin that enforces NetworkPolicy:

- **GKE**: Dataplane V2, or network policy enforcement (`--enable-network-policy`).
- **EKS**: The VPC CNI with `enableNetworkPolicy` set to `"true"`.
- **AKS**: Azure CNI Powered by Cilium, Calico, or Azure Network Policy Manager.
- **OpenShift**: OVN-Kubernetes, the default plugin.

Flannel alone doesn't enforce NetworkPolicy.

To enable the policy, review these settings under `sandboxNetworkPolicy` in `values.yaml` against
your cluster:

- `internet.blockedCIDRs`: Add your node, pod, and Service CIDRs if any fall outside the defaults.
  If your Kubernetes API server endpoint is public, add its IP
  (`kubectl -n default get endpointslices -l kubernetes.io/service-name=kubernetes`).
- `ingressController`: Match your ingress controller's pods and container ports. Sandboxes reach
  runtime URLs and the app at their public hostnames. If those hostnames resolve to an internal
  load balancer or to node IPs (a NodePort or hostPort ingress controller), add those addresses as
  `ipBlock` entries and add the ports that clients connect to, usually 80 and 443.
- `extraEgress`: Add the internal destinations that sandboxes need, such as git servers, proxies,
  package mirrors, and private LLM endpoints.
- `ipv6.enabled`: Set to `true` on IPv6 and dual-stack clusters. If your nodes or pods use global
  IPv6 addresses, add those ranges to `ipv6.blockedCIDRs`.

```yaml
sandboxNetworkPolicy:
  enabled: true
  extraEgress:
    - to:
        - ipBlock:
            cidr: 10.20.0.15/32  # Internal git server
      ports:
        - protocol: TCP
          port: 443
```

The `dns` and `ingressController` rules use the NetworkPolicy egress rule format. When you
override `to` or `ports`, your list replaces the default list.

#### GKE

The defaults work on GKE. If your cluster uses NodeLocal DNSCache without Dataplane V2 and its
Service range is private, add the kube-dns Service IP
(`kubectl -n kube-system get svc kube-dns`) to the DNS rule:

```yaml
sandboxNetworkPolicy:
  enabled: true
  dns:
    to:
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: kube-system
        podSelector:
          matchExpressions:
            - key: k8s-app
              operator: In
              values: [kube-dns, node-local-dns]
      - ipBlock:
          cidr: 10.3.0.10/32  # Your kube-dns Service IP
```

#### EKS

Sandboxes reach an internet-facing load balancer through the internet rule. For an internal load
balancer, add its subnets to `ingressController` as described above.

In its default `standard` mode, the VPC CNI allows all traffic from a new pod until it applies the
pod's policies, which takes a few seconds. To block traffic until then, set
`NETWORK_POLICY_ENFORCING_MODE` to `strict`. Strict mode requires a network policy for every pod
in the cluster.

#### AKS

The defaults block `168.63.129.16`, the Azure platform endpoint. If your node pools use LocalDNS,
add its addresses to the DNS rule:

```yaml
sandboxNetworkPolicy:
  enabled: true
  dns:
    to:
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: kube-system
        podSelector:
          matchExpressions:
            - key: k8s-app
              operator: In
              values: [kube-dns, node-local-dns]
      - ipBlock:
          cidr: 169.254.10.10/32
      - ipBlock:
          cidr: 169.254.10.11/32
```

With Azure CNI Powered by Cilium, LocalDNS also needs the policy described in
[Microsoft's LocalDNS guidance](https://learn.microsoft.com/en-us/azure/aks/azure-cni-powered-by-cilium#is-aks-local-dns-supported-with-azure-cni-powered-by-cilium).

#### OpenShift

OpenShift serves cluster DNS from the `openshift-dns` namespace on port 5353. This example also
allows the default OpenShift router:

```yaml
sandboxNetworkPolicy:
  enabled: true
  dns:
    to:
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: openshift-dns
    ports:
      - protocol: UDP
        port: 5353
      - protocol: TCP
        port: 5353
  ingressController:
    to:
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: openshift-ingress
        podSelector:
          matchLabels:
            ingresscontroller.operator.openshift.io/deployment-ingresscontroller: default
    ports:
      - protocol: TCP
        port: 80
      - protocol: TCP
        port: 443
```

If the router uses the `HostNetwork` endpoint publishing strategy, allow your node CIDR instead,
as described in the next section.

#### On-Premises and Other Clusters

If your ingress controller listens on node IPs through a NodePort or hostPort, add your node CIDR
and the ports that clients connect to:

```yaml
sandboxNetworkPolicy:
  enabled: true
  ingressController:
    to:
      - namespaceSelector: {}
        podSelector:
          matchLabels:
            app.kubernetes.io/name: traefik
      - ipBlock:
          cidr: 10.0.1.0/24  # Your node CIDR
    ports:
      - protocol: TCP
        port: 8000
      - protocol: TCP
        port: 8443
      - protocol: TCP
        port: 80
      - protocol: TCP
        port: 443
```

### Client IP Addresses

By default the app records the address that connects to it. Behind an ingress controller, that is
the controller's address. The audit log then shows the same IP address for every event, and the
per-IP rate limit counts all users as one caller.

To record the caller's address, list the proxies that the app should trust:

```yaml
env:
  FORWARDED_ALLOW_IPS: "10.42.0.0/24"  # Your ingress controller's addresses
```

The value is a comma-separated list of IP addresses and CIDR ranges. For a request from one of
them, the app takes the caller's address from `X-Forwarded-For` and the scheme from
`X-Forwarded-Proto`. The recorded IP address is reliable only when all three of these hold:

- **Only the ingress controller is trusted.** Any workload in the range that can reach the app's
  port directly can send its own `X-Forwarded-For` and choose the address that is recorded.
  Sandboxes run agent code, and by default they run in the release namespace and can reach
  `openhands-service`. If the range includes sandbox pods, as the whole pod CIDR does, a sandbox can
  forge the IP address in the audit log. If your ingress controller has no address range of its
  own, enable [Sandbox Network Isolation](#sandbox-network-isolation) first, so that sandboxes
  reach the app only through the ingress controller. If the controller runs on the pod network, you
  can set `appNetworkPolicy.enabled: true` instead. The app's pods then accept connections from
  every pod except a sandbox, and from no caller that isn't a pod. Other workloads in the range can
  still set the address.
- **The ingress controller sees the caller.** A `LoadBalancer` or `NodePort` Service with
  `externalTrafficPolicy: Cluster`, the default, replaces the caller's address with a node address,
  and the app records that. Set `externalTrafficPolicy: Local` on the controller's Service, and run
  the controller on every node that receives traffic.
- **The ingress controller replaces the header.** Traefik and ingress-nginx ignore an
  `X-Forwarded-For` sent by a client unless you configure them to trust it
  (`forwardedHeaders.trustedIPs`, `use-forwarded-headers`). If you do, trust only your load
  balancer.

### Secret Proxy (beta)

Off by default. Setting `secretProxy.enabled: true` deploys a managed
[Iron Proxy](https://docs.iron.sh/deploy/kubernetes) that sandboxes of one named
Sandbox Spec can use as their HTTPS proxy. The proxy pulls its policy from the
OpenHands app. Leaving it disabled renders nothing and changes no existing env.

When enabled, the chart renders:

- The `openhands-secret-proxy` ServiceAccount, Deployment and ClusterIP Service,
  in the release namespace. The Service exposes only the CONNECT listener
  (`tunnelPort`, default 8443) and the HTTP listener (`httpPort`, default 8080).
- The `openhands-secret-proxy-ingress` NetworkPolicy. It admits only pods in the
  sandbox namespace labeled
  `sandbox.openhands.dev/egress-group: <secretProxy.sandbox.egressGroup>`, and
  only on those two ports.
- When `sandboxNetworkPolicy.enabled`, the `openhands-secret-proxy-sandbox-egress`
  NetworkPolicy in the sandbox namespace. It lets the same labeled pods reach
  the proxy, which the sandbox egress policy otherwise blocks as a pod address.
- When the chart manages the root Ingress, it sends `/api/secret-proxy` to a
  backend with no endpoints. Iron Proxy syncs directly through the in-cluster
  OpenHands Service. Verify your ingress controller rejects the route without
  falling back to the app. If you manage your own ingress or gateway, block
  this path and its subpaths there before enabling the beta.
- `SECRET_PROXY_ENABLED=true`, `SECRET_PROXY_CONTROL_TOKEN` (from the existing
  token Secret) and `SECRET_PROXY_REQUIRED_EGRESS_GROUP` on the app. These go
  through the chart's env de-duplication, so a key in `env` overrides any of
  them. The token reaches every workload that shares the app env, as other app
  secrets already do.

Only the Iron Proxy pod mounts the CA private key and gets the token as
`IRON_PROXY_TOKEN`. The Service, the sandboxes and their Sandbox Spec values
never carry either. Create a dedicated CA for Iron Proxy. Reusing an
organization or cluster CA would give the proxy a signing key trusted by other
workloads and users.

#### Version and compatibility

The proxy works only when the app and the Runtime API images support it. The
chart's bundled images don't support it yet:

| Component | Bundled by this chart | Requirement |
| --- | --- | --- |
| Iron Proxy | `0.61.0` (`secretProxy.ironProxy.image.tag`, no default repository) | `0.61.0`. The env contract below was checked against the public `v0.61.0` tag. Recheck it before you change the tag. |
| OpenHands Enterprise app | `1.106.0` (`image.tag`). It doesn't serve the Secret Proxy endpoints. | A release with the Secret Proxy sync endpoint (`/api/secret-proxy/api/v1/proxy/sync`) that reads `SECRET_PROXY_ENABLED`, `SECRET_PROXY_CONTROL_TOKEN` and `SECRET_PROXY_REQUIRED_EGRESS_GROUP`. That work (OpenHands/enterprise#1655 and OpenHands/enterprise#1679) was not released when this was written. |
| Runtime API | `0.20.0` (`runtime-api.image.tag`). It doesn't support egress groups. | A release that accepts `egress_group` on a Sandbox Spec and `SANDBOX_EGRESS_GROUPS`, and labels the pods `sandbox.openhands.dev/egress-group`. That work (OpenHands/runtime-api#860) was not released when this was written. |
| Cluster | n/a | A network plugin that enforces NetworkPolicy (see Sandbox Network Isolation). |

No minimum release is named here because none has shipped yet. Before you
enable the proxy, set `image.tag` and `runtime-api.image.tag` to releases whose
notes include this support. With the bundled versions nothing fails loudly:

- An older Runtime API may ignore `egress_group` and start the spec's pods
  without the label, so the proxy's NetworkPolicy refuses them.
- If the app doesn't serve the sync endpoint, Iron Proxy logs a warning and
  keeps retrying. A managed proxy refuses requests until its first sync
  succeeds, but its TCP probes still report Ready. See "Qualify before use".

The chart sets these Iron Proxy 0.61.0 variables. Use `secretProxy.ironProxy.env`
for other Iron Proxy settings, such as `IRON_LOG_LEVEL`. Setting any variable in
this table there fails the render, except `IRON_CONTROL_PLANE_POLL_INTERVAL`.

| Variable | Source |
| --- | --- |
| `IRON_PROXY_TOKEN` | `controlToken.existingSecret` / `controlToken.key`. Turns on managed mode. |
| `IRON_CONTROL_PLANE_URL` | `ironProxy.controlPlaneUrl`. A base ending in `/api/secret-proxy`, because Iron Proxy adds `/api/v1/proxy/sync` itself. After a trailing slash is trimmed, it must end exactly in `/api/secret-proxy`, or the render fails. |
| `IRON_CONTROL_PLANE_POLL_INTERVAL` | `ironProxy.pollInterval`. Omitted when empty. |
| `IRON_PROXY_TUNNEL_LISTEN` | `:<tunnelPort>`. Explicit HTTP CONNECT. |
| `IRON_PROXY_HTTP_LISTEN` | `:<httpPort>`. |
| `IRON_PROXY_HTTPS_LISTEN` | `127.0.0.1:8444`, or `8445`/`8446` if a listener above uses that port. The transparent HTTPS listener is unused. Pinning it keeps it off the privileged default `:443`, so the non-root pod needs no `NET_BIND_SERVICE`. |
| `IRON_DNS_ENABLED` | `false`. Sandboxes reach the proxy through `HTTPS_PROXY`, so the DNS server (default `:53`) is off. |
| `IRON_PROXY_UPSTREAM_DENY_CIDRS` | Set only when `sandboxNetworkPolicy.enabled`. For each address family it holds that family's `blockedCIDRs` (`sandboxNetworkPolicy.internet` for IPv4, `sandboxNetworkPolicy.ipv6` for IPv6) when the family is enabled, or the whole family (`0.0.0.0/0` or `::/0`) when it is disabled. Iron Proxy's built-in metadata and loopback ranges are always added, because a custom list would otherwise drop them. Unset, Iron Proxy keeps its built-in list. |
| `IRON_TLS_CA_CERT` / `IRON_TLS_CA_KEY` | `<ca.mountPath>/ca.crt` and `<ca.mountPath>/ca.key`, mounted from `ca.existingSecret`. |

When `sandboxNetworkPolicy` is enabled, Iron Proxy denies requests to the
blocked IP ranges and to address families whose internet access is disabled.
A proxy-delivered secret can't authenticate to a host in those ranges. A request
through Iron Proxy receives 502. Adding the hostname to `NO_PROXY` sends the
request directly, so the app at that destination receives the placeholder
without credential substitution.

For direct access to an internal host, such as the relay, allow the destination
in `sandboxNetworkPolicy.extraEgress` and add its hostname to the Sandbox Spec's
`NO_PROXY`. With sandbox network policy enabled, the chart also rejects chained
forward proxies so Iron Proxy checks the address it connects to.

#### Proxy values

Generate a high-entropy control token and create its Secret in the release
namespace before enabling the proxy.

```sh
openssl rand -hex 32 | tr -d '\n' |
  kubectl --namespace openhands create secret generic secret-proxy-control-token \
    --from-file=control-token=/dev/stdin
```

```yaml
secretProxy:
  enabled: true
  controlToken:
    existingSecret: secret-proxy-control-token   # key: control-token
  ironProxy:
    image:
      repository: registry.example.com/mirror/iron-proxy
      tag: "0.61.0"
    controlPlaneUrl: http://openhands-service.<release-namespace>.svc.cluster.local:3000/api/secret-proxy
    ca:
      existingSecret: secret-proxy-ca             # keys: tls.crt, tls.key
  sandbox:
    egressGroup: secret-proxy
```

#### Scope the proxy to one Sandbox Spec

The chart never sets proxy or CA env globally. Don't put `HTTP(S)_PROXY`,
`NO_PROXY` or any credential in `global.agentServerEnv`, `agentServerEnv` or
`env.OH_AGENT_SERVER_ENV`. The warm-runtime config merges `global.agentServerEnv`
over each Sandbox Spec's `environment`, so a global value would replace the
spec's value.

Add the proxy env to the intended Sandbox Spec only, and give that spec the
egress group:

```yaml
runtime-api:
  env:
    # Groups the Runtime API accepts in a Sandbox Spec's egress_group.
    SANDBOX_EGRESS_GROUPS: secret-proxy
  warmRuntimes:
    configsByName:
      secret_proxy:
        name: v1_secret_proxy
        # An image whose system trust store also contains the Iron Proxy public
        # CA certificate (see below).
        image: registry.example.com/agent-server-secret-proxy:<tag>
        working_dir: /workspace/project
        command: [/usr/local/bin/openhands-agent-server, "--port", "60000"]
        # No warm pods. Every sandbox of this spec starts fresh.
        count: 0
        # The Runtime API labels this spec's pods
        # sandbox.openhands.dev/egress-group=secret-proxy. That label is what the
        # proxy's NetworkPolicy admits.
        egress_group: secret-proxy
        environment:
          HTTPS_PROXY: http://openhands-secret-proxy.<release-namespace>.svc.cluster.local:8443
          https_proxy: http://openhands-secret-proxy.<release-namespace>.svc.cluster.local:8443
          # Use the exact app hostname and preserve existing bypass entries.
          NO_PROXY: localhost,127.0.0.1,<app hostname>,<existing entries>,<internal relay hostname>
          no_proxy: localhost,127.0.0.1,<app hostname>,<existing entries>,<internal relay hostname>
```

Include the hostname of the OpenHands app itself in both bypass variables so
the agent server sends event callbacks, LLM key refreshes, and requests to the
app's MCP endpoint directly. If the app resolves to an internal load balancer,
make sure that address is allowed under `sandboxNetworkPolicy.ingressController`.
Include any other hostnames intended to use that direct rule or
`sandboxNetworkPolicy.extraEgress` in both bypass variables.

With `count: 0`, the spec keeps no warm pool. Every sandbox that uses it is a
fresh launch built from the spec, with its egress group label and proxy env
set, rather than a claimed prewarmed pod. It is not a fuse spec: leave
`fuse_s3_mount` unset. Naming a spec with `egress_group` as `warmRuntimes.fuse.baseName` fails the render. Its
sandboxes then get the normal persistent workspace volume, and no derived fuse
pool copies its proxy settings. Specs without `egress_group` render as before
and get no proxy env.

`HTTPS_PROXY` points at the CONNECT listener. This example leaves plain-HTTP
egress off the proxy. Route `HTTP_PROXY` through the proxy only after you check
that the listener handles your traffic.

CA trust: add only the Iron Proxy public certificate (`tls.crt`, never
`tls.key`) to the sandbox image's system trust store, for example with
`update-ca-certificates`, so that it is added alongside the public roots. Don't
point `GIT_SSL_CAINFO`, `SSL_CERT_FILE` or `REQUESTS_CA_BUNDLE` at a file that
holds only the proxy CA. Standard Git trust and public CA trust, including the
roots that public GitLab uses, must keep working.

#### Qualify before use

The Iron Proxy readiness and liveness probes only check that the CONNECT
listener accepts TCP connections. A ready pod does not prove that a managed sync
succeeded or that its policy is current. Before you rely on the proxy:

1. Check the Iron Proxy logs to confirm that managed mode is on and that a sync
   from `<controlPlaneUrl>/api/v1/proxy/sync` succeeded.
2. Change a policy in the app, and confirm that the proxy picks it up within
   the poll interval.
3. From a sandbox of the labeled spec, confirm that HTTPS traffic goes through
   the proxy and that hosts in `NO_PROXY` bypass it. From a sandbox of another
   spec, confirm that it can't connect to the proxy.
4. Start a conversation with the grouped Sandbox Spec. Confirm that the app
   receives its events over the configured hostname, including when that name
   resolves privately.
5. Confirm that the app's ingress rejects the sync route and that Iron Proxy
   still syncs through the in-cluster Service.
6. Confirm that `git` over HTTPS to public hosts and the relay still verifies
   TLS.

A live placeholder can be redeemed by any client that can reach Iron Proxy, on
the secret's approved destinations. Keep `secretProxy.networkPolicy.enabled`
on unless you enforce an equivalent policy that limits who can reach the proxy.
Your cluster must enforce that policy. Kubelet probe behavior varies by network
plugin.

## Upgrading

To upgrade the chart:

```bash
helm upgrade openhands -n openhands . -f my-values.yaml -n openhands
```

### Keycloak 26.3 to 26.8

The bundled Keycloak moves from `bitnamilegacy/keycloak:26.3.0` to Keycloak 26.8.2. On first start, Keycloak migrates its database to the 26.8 schema, and Keycloak 26.3 cannot run against it afterwards.

`helm upgrade` backs the database up first. A pre-upgrade hook (`keycloak.preUpgradeBackup`) reads the schema version from Keycloak's `migration_model` table and, when it differs from the version in `keycloak.image.tag`, copies `bitnami_keycloak` to `bitnami_keycloak_backup_26_3_0` on the same server while Keycloak 26.3 is still running. It runs after the other pre-upgrade hooks, so a failed check such as a Strict budget preflight stops the upgrade before the copy. If the copy fails, the upgrade stops before anything changes; the reason is in the log of the `<release>-keycloak-backup` Job. That includes a copy still running after `keycloak.preUpgradeBackup.activeDeadlineSeconds` minus 60 seconds (240 by default), for example one blocked by a lock on a Keycloak table; raise it for a large database. If the backup database already exists, the hook keeps it rather than copying again. So if an earlier attempt stopped after the backup but before Keycloak 26.8 started (for example, a manifest failed to apply or the 26.8 image could not be pulled), drop `bitnami_keycloak_backup_26_3_0` before retrying, or the backup will miss changes made since that attempt. The hook needs a database user that can `CREATE DATABASE` (the bundled `postgres` user can) and PostgreSQL 17 or older, since it runs `pg_dump` 17. If yours does not, back up the database yourself and upgrade with `keycloak.preUpgradeBackup.enabled=false` (on Replicated, untick **Back Up Keycloak Database Before Upgrade** under **Upgrade Checks**). The hook does not run under `helm template`, so ArgoCD and similar tools must back up by hand:

```bash
kubectl exec -n openhands <release>-postgresql-0 -- \
  sh -c 'PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -U postgres -Fc -d bitnami_keycloak' > keycloak-26.3.dump
```

To roll back, scale the `keycloak` StatefulSet to 0, swap the databases, and upgrade with `keycloak.image` set back to `docker.io/bitnamilegacy/keycloak:26.3.0-debian-12-r0`:

```sql
ALTER DATABASE bitnami_keycloak RENAME TO bitnami_keycloak_26_8_2;
ALTER DATABASE bitnami_keycloak_backup_26_3_0 RENAME TO bitnami_keycloak;
```

If you skip the swap, the hook stops the upgrade with a message, because Keycloak 26.3 cannot start on the 26.8 schema.

The rollback does not keep changes made on 26.8, such as new Keycloak users. They stay in `bitnami_keycloak_26_8_2`.

On Replicated, the admin console has no rollback button, so run these steps on the cluster. For an online install, keep the image proxy path: run `helm upgrade` with `--reuse-values`, `keycloak.image.repository=proxy/openhands/docker.io/bitnamilegacy/keycloak`, and `keycloak.image.tag=26.3.0-debian-12-r0`. The admin console does not know about this `helm upgrade` and continues to show the new release. The next deploy from the admin console applies Keycloak 26.8 again. This includes a **Redeploy**, a config change, and an update. The hook backs up the restored 26.3 database again before Keycloak migrates it.

To go forward to 26.8 again, find the cause in the `keycloak-0` log of the failed 26.8 start. If the cause is in your setup, fix it, and then upgrade without the 26.3 image setting. On Replicated, deploy from the admin console. If the cause is in Keycloak 26.8 or in this chart, contact OpenHands support. Do not deploy until a release with a fix is available. If automatic deployments are on, turn them off until then.

With a manual dump, restore it into an empty `bitnami_keycloak` with `pg_restore` instead. Once 26.8 has run long enough that you will not roll back, drop `bitnami_keycloak_backup_26_3_0`. The hook never drops backups, and every later upgrade that changes the Keycloak version, patch releases included, adds another full copy of the database, so drop old `bitnami_keycloak_backup_*` databases before they fill the PostgreSQL volume.

Patch upgrades can migrate one way too. Keycloak 26.8.2 runs a data migration on first start, so an upgrade from 26.8.0 backs up to `bitnami_keycloak_backup_26_8_0`. To roll back to 26.8.0, follow the steps above with that backup database, and upgrade with `keycloak.image.tag=26.8.0-debian-12-oh3`. Keep `keycloak.image.repository` as it is. The `helm upgrade` notes warn only about an upgrade from 26.3, not about a patch upgrade.

Keycloak 26.8.2 also rejects Admin REST API tokens that lack the `kc-admin-api` client scope, and its migration adds that scope only to the built-in clients. The chart adds it to the app's admin client (`KEYCLOAK_ADMIN_CLIENT_ID`, `openhands-provisioner` on Replicated). That needs a login as the Keycloak `admin` user, with the console password (`keycloak-admin` secret, key `admin-ui-password`) or the bootstrap admin password.

- When the running Keycloak is older than 26.8.2, a pre-upgrade hook checks that login while the old Keycloak still runs. If neither password works, or Keycloak does not answer for 4 minutes, it stops the upgrade before the backup and the migration. The reason is in the log of the `<release>-keycloak-admin-api-check` Job. The Job log says which password to set (on Replicated, **Keycloak Admin Password**). While the app's admin client still works on the old Keycloak, any new console password works, because the check applies it to the `admin` user before Keycloak migrates. Otherwise, set the current password of the `admin` user. To deploy a fix while Keycloak cannot answer, turn the check off with `keycloak.preUpgradeAdminCheck.enabled=false` (on Replicated, **Check Keycloak Admin Login Before Upgrade** under **Upgrade Checks**), and if the admin login then fails after the migration, add the scope to the admin client yourself.
- An `admin` user with a one-time password or a required action cannot sign in with a password, so the check stops the upgrade. Remove them from the `admin` user in the `master` realm first.
- A post-upgrade hook (`<release>-keycloak-admin-api-fix`) adds the scope. It waits for Keycloak 26.8.2 to start, so run `helm upgrade` with `--timeout 10m` or longer.
- `helm template` (ArgoCD) runs neither hook, so nothing checks the admin login before the migration. The `keycloak-config` init container of the `openhands` pod waits for Keycloak 26.8.2 and adds the scope. The move to 26.8.2 restarts that pod.
- The hook and the init container wait up to 9 minutes. If Keycloak is still older than 26.8.2 after that, they fail and the log says why. One cause is a `keycloak.image.digest` that pins an older image than `keycloak.image.tag`. The init container then restarts and waits again.

## Uninstallation

To uninstall the chart:

```bash
helm uninstall openhands -n openhands
```

Note: This will not delete any PVCs or secrets created. You'll need to delete those manually if desired.

### Budget policy changes

The bundled LiteLLM proxy uses unmodified 1.110.4 pinned by digest and
`litellm-helm.proxy_config.general_settings.user_api_key_cache_ttl: 0`.
Both are required for a budget change (including disabling a user's limit)
to affect the next request using an existing key. Older proxies can keep enforcing
a removed limit from cached authorization data, even after a successful save.
This increases authorization database reads; production throughput has not been
load-tested. It does not enable or disable LLM response caching. If you use an
external LiteLLM proxy, configure and validate the same behavior there.


## Automations chart configuration

Local Automations defaults on. It requires configuration before the chart can
render; incomplete prerequisites fail before a rollout. This is a breaking
change: an existing install that upgrades with unchanged values fails to render
until it either configures the inputs below or sets `automation.enabled: false`.
Nothing is applied when the render fails. These inputs apply to the app and
secrets charts, which are separate releases:

- Set `automation.filestore.type` explicitly (`s3` or `gcs`), and configure its
  package bucket, endpoint and credentials/identity. App conversation storage is
  separate and is not changed by this feature.
- Use durable `automation.database` storage. For a fresh shared PostgreSQL, set
  `postgresql.primary.persistence.enabled: true`; `existingClaim` alone does not
  enable persistence. For a pre-provisioned external DB, configure its connection
  and password Secret and set `createDatabaseUser: false`.
- Provision the existing automation service, webhook, Git-sync, KV and DB password
  Secrets first. The companion chart defaults on and requires the corresponding
  nonempty `config.automation_service_key`, `config.automation_webhook_secret`,
  `config.automation_git_sync_secret`, `config.automation_kv_secret` and
  `config.automations_db_password` values (the DB password may fall back to
  `config.postgres_password`). Retain existing key
  values; the chart does not generate or rotate encryption keys.
- An enabled upgrade requires `automation.upgradeAcknowledged: true` after backup
  and review. Pin `automation.database.createDatabaseUser` to its deployed mode.
  Online guards reject DB/package-store repointing, adding superuser bootstrap,
  and an in-place emptyDir-to-PVC conversion. The acknowledgment migrates nothing.
- Set `automation.enabled: false` to retain the former default-off behavior.
  Keep existing Secrets for a previously active service, even while disabled.
  For an installation that never used Automations, its secrets release may also
  explicitly set `automation.enabled: false`.

Explicit app auth/forwarding overrides remain supported. For a separately
managed service, disable the local dependency and configure `automationService.*`
and its existing auth Secrets. See the [configured values example](examples/enterprise-automations.yaml)
and [external-service values example](examples/external-automations.yaml).

Secret/data-path lookup guards require an online render in an existing namespace
and read access to its default ServiceAccount and exact referenced Secrets.
Client-only/GitOps rendering cannot prove these prerequisites exist. Live
upgrade/execution qualification remains open. Provider installation docs and
skills will be a separate PR after platform review of this Helm change.

### Custom sandbox images and rotating registry credentials

For Replicated installs, enable **Use a Custom Sandbox Image** and set the
repository and tag. **Existing Sandbox Image Pull Secret** accepts the name of a
customer-managed `kubernetes.io/dockerconfigjson` Secret. It takes precedence over
the static registry username/password fields. Create the Secret before deploying,
in the namespace where sandbox pods run (`openhands` by default; the runtime-api
`sandbox_namespace` / `K8S_NAMESPACE` setting can change it).

Use a distinct name such as `sandbox-ecr-credentials`. The name
`sandbox-image-pull-secret` is reserved for the chart-managed static credentials;
the Admin Console and the chart both reject it. When switching from static
credentials, create the new Secret first; the old chart-managed Secret is removed
on the next deploy. OpenHands references the external Secret but does not create,
update, or refresh its contents. Keep its name stable so a credential controller
can rotate its data without another OHE deployment. Clearing the field returns to
the static credentials and leaves the external Secret in place.

New sandboxes, warm ones included, use the Secret selected when they are created.
Running sandboxes do not need a restart. A sandbox created before the switch keeps
pointing at the previous Secret: it restarts normally while its image is still on
the node, but cannot pull that image again once the previous Secret is gone.

On an Embedded Cluster install, run `kubectl` from `sudo ./openhands shell` on the
node, for example:

```bash
kubectl -n openhands create secret docker-registry sandbox-ecr-credentials \
  --docker-server=<account>.dkr.ecr.<region>.amazonaws.com \
  --docker-username=AWS --docker-password="$(aws ecr get-login-password --region <region>)"
```

For plain Helm installs, the equivalent runtime-api value is:

```yaml
runtime-api:
  env:
    RUNTIME_IMAGE_PULL_SECRETS: sandbox-ecr-credentials
```

Amazon ECR authorization tokens expire after 12 hours. Configure your credential
controller or scheduled job to obtain and update the Secret well before expiration
(for example every 6 hours), using an IAM identity allowed to request ECR tokens
and an RBAC identity scoped to update that Secret. Monitor failed refreshes. A
static ECR token pasted into the Admin Console does not rotate automatically.
Validate rotation by starting a sandbox on a node that must pull the image; a
cached image does not establish that the registry credentials work. After a
refresh, Kubernetes may still back off before retrying a previously failed pull.

On EKS, prefer the cluster's existing ECR image-pull authentication when available:
the worker node IAM role, or the Fargate pod execution role. A workload's IRSA role
alone is not the default image-pull identity. On other Kubernetes installations,
a kubelet image credential provider is another administrator-managed option.
These node mechanisms are separate from OpenHands' static credential fields.

References: [ECR authentication](https://docs.aws.amazon.com/AmazonECR/latest/userguide/registry_auth.html),
[ECR on EKS](https://docs.aws.amazon.com/AmazonECR/latest/userguide/ECR_on_EKS.html),
[Kubernetes image pull secrets](https://kubernetes.io/docs/concepts/containers/images/),
and [kubelet credential providers](https://kubernetes.io/docs/tasks/administer-cluster/kubelet-credential-provider/).
