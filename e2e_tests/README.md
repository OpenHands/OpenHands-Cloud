# OpenHands Cloud end-to-end tests

This directory contains the Playwright harness and release-level end-to-end tests for OpenHands Cloud. The Argo WorkflowTemplate checks out an explicit OpenHands-Cloud revision and runs these tests against the release environment supplied through `BASE_URL`.

## Requirements

- Node.js 20 or newer
- A supported Playwright browser
- An explicit non-production or intentionally selected release target
- Three credential sets: Keycloak admin, Returning User (GitHub), and New User (synthetic Keycloak-native) — or pre-generated Playwright storage states for the two user roles

> **Opt-in roles:** Each user role is enabled by setting its own username env var (`RETURNING_GITHUB_USERNAME` for the federated GitHub user, `KEYCLOAK_NEW_USER_USERNAME` for the synthetic Keycloak-native user). Leave either unset (or empty) to skip that role entirely — its setup project and test projects are excluded from the run. This is useful for fresh clusters (e.g. a spun-up test cluster with no existing users) where the "returning" path doesn't apply, or where only one role is relevant.

## Install

```bash
cd e2e_tests
npm ci
npx playwright install chromium
```

## Run

`BASE_URL` is required; the harness has no default deployment target.

```bash
BASE_URL=https://release-under-test.example.test npm run test:chromium
```

Useful checks:

```bash
npm run lint
BASE_URL=https://release-under-test.example.test \
  npx playwright test tests/001-home.spec.ts --list
```

### Budget certification

`tests/009-budgets.spec.ts` is a destructive, serial certification suite for a
dedicated test organization. It verifies stable cycle-anchored caps,
authoritative LiteLLM reporting, optional Slack alerts, direct SDK enforcement,
missing membership recovery, unmapped service identities, and cleanup from
fresh database sessions. It will not run unless
`BUDGET_E2E_MUTATION_CONFIRMED=true`, and it rejects personal or non-test
organizations by default.

`tests/010-personal-budget-guards.spec.ts` is a non-destructive companion that
drives every budget entry point against the returning user's own personal
workspace. Each call must be rejected with `400` and the personal-workspace
detail message. When `BUDGET_E2E_DATABASE_URL` is configured, the test also
verifies that none of the budget tables gained a row for the personal org — the
same invariant the `148_remove_personal_org_budget_settings` migration enforces.
The database verification is optional; the functional API rejection tests provide
high confidence even without database access.

Configure the protected GitHub environment `budget-e2e-staging` with:

| Kind     | Name                                  | Purpose                                                      |
| -------- | ------------------------------------- | ------------------------------------------------------------ |
| Variable | `BUDGET_E2E_SCHEDULE_ENABLED`         | Set to `true` only after the protected contract is ready     |
| Variable | `BUDGET_E2E_RUNNER`                   | Optional runner label with network access; defaults to `ubuntu-latest` |
| Variable | `BUDGET_E2E_BASE_URL`                 | HTTPS URL of the test deployment                             |
| Variable | `BUDGET_E2E_ORG_ID`                   | Dedicated non-personal test organization UUID                |
| Variable | `BUDGET_E2E_LITELLM_URL`              | Admin-reachable URL of the deployment's LiteLLM proxy        |
| Variable | `BUDGET_E2E_DIRECT_MODEL`             | Billable proxy model alias used by direct SDK-style requests |
| Variable | `BUDGET_E2E_EXPECTED_LITELLM_VERSION` | Expected readiness version; defaults to `1.94.1`             |
| Variable | `BUDGET_E2E_SERVICE_USER_ID`          | Existing LiteLLM-only identity in the test organization team |
| Variable | `BUDGET_E2E_SLACK_CHANNEL_ID`         | Optional test alert channel ID                               |
| Variable | `BUDGET_E2E_SLACK_CHANNEL_NAME`       | Optional test alert channel name                             |
| Variable | `BUDGET_E2E_SLACK_TEAM_ID`            | Optional Slack workspace/team ID                             |
| Secret   | `BUDGET_E2E_GITHUB_USERNAME`          | Returning test administrator username                        |
| Secret   | `BUDGET_E2E_GITHUB_PASSWORD`          | Returning test administrator password                        |
| Secret   | `BUDGET_E2E_GITHUB_TOTP_SECRET`       | Optional TOTP seed for that account                          |
| Secret   | `BUDGET_E2E_DATABASE_URL`             | PostgreSQL connection string for the test deployment         |
| Secret   | `BUDGET_E2E_LITELLM_API_KEY`          | LiteLLM admin key                                            |
| Secret   | `BUDGET_E2E_SERVICE_API_KEY`          | Virtual key for the LiteLLM-only service identity            |
| Secret   | `BUDGET_E2E_SLACK_BOT_TOKEN`          | Optional token allowed to read the test alert channel        |

The suite opens a direct PostgreSQL connection to snapshot cycle state and
restore it after the destructive run. For a Replicated instance whose database
is private, set `BUDGET_E2E_RUNNER` to a self-hosted runner label with network
access to that database. Do not expose PostgreSQL publicly for a GitHub-hosted
runner. `ubuntu-latest` is appropriate only when every configured endpoint is
intentionally reachable from GitHub Actions.

Scheduled certification is opt-in. Leave `BUDGET_E2E_SCHEDULE_ENABLED` unset
or set to `false` while provisioning the environment; manual dispatch remains
available. Enable the schedule only after a complete manual run passes.

Slack verification is optional. Configure all four `BUDGET_E2E_SLACK_*`
settings together to exercise the alert path. If all four are omitted, the
suite executes the non-Slack scenarios and explicitly reports issue 5 as
skipped. A partial Slack configuration is rejected.

For Azure coverage, point `BUDGET_E2E_DIRECT_MODEL` at an Azure-backed model
alias already configured in the deployment's LiteLLM proxy. Direct requests use
only the generated virtual key in the `Authorization` header, matching an
OpenAI-compatible SDK configured with the LiteLLM base URL. Calls sent directly
to Azure or another provider bypass the deployment and are intentionally
outside this budget contract.

Before the first run, create the LiteLLM-only service identity and virtual key
in the dedicated team, but do not add that identity to the OpenHands
organization. Give it no member cap or a deliberately chosen cap; the suite
records the original value and proves maintenance does not rewrite it. When
Slack verification is enabled, use a test channel because the suite emits a
real alert.

Run the protected `Budget Incident E2E` workflow manually after deploying the
candidate enterprise image. Download the Playwright artifact and retain the
JSON evidence with the tested image SHA and release sequence. Scheduled runs
reuse the same protected contract.

### Super Admin dashboard and first install

Both specs need the instance's **Enable Super Admin Dashboard** option (the
`ENABLE_SUPER_ADMIN` and `OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_SUPER_ADMIN`
variables). They skip when it is off.

`tests/013-super-admin-dashboard.spec.ts` opens the dashboard from Settings,
then works through organization, Super Admin, membership and account actions
on a throwaway user and organizations. It deletes them afterwards. It runs for
whichever role is a Super Admin, and skips unless user provisioning is enabled.
When the Returning User is not a Super Admin and `SUPER_ADMIN_API_KEY` is set,
the spec grants it Super Admin through that key for the run and revokes the
grant afterwards. Its emails use `example.com`, because the server rejects
`.test` addresses.

`tests/012-first-install.spec.ts` walks the `/install` wizard. That wizard only
exists for the first user to sign in after a fresh install with the option
already on. The spec therefore runs only when the Returning User is that first
Super Admin and the wizard is still pending, and skips on every long-lived
instance. When the wizard sends a user to `/install` at sign-in, the login
helper goes to the app home and leaves the wizard for the spec. To run the spec
again on the same instance, the first Super Admin can reopen the wizard with
`PATCH /api/admin/setup-state` and the body `{"wizard_completed": false}`.

### Run through an Argo WorkflowTemplate

Operators with access to an Argo installation can submit the test harness from
a preconfigured `WorkflowTemplate`. Use placeholders for deployment-specific
names; do not copy credentials into the command or this repository.

```bash
argo submit \
  --namespace <workflow-namespace> \
  --from workflowtemplate/<workflow-template-name> \
  --generate-name <workflow-run-prefix> \
  --parameter target-url=https://release-under-test.example.test \
  --parameter keycloak-admin-secret=<keycloak-admin-secret-name> \
  --parameter test-path=tests/001-home.spec.ts \
  --watch
```

- `<workflow-namespace>` and `<workflow-template-name>` identify the
  preconfigured workflow in your Argo installation.
- `<workflow-run-prefix>` controls the readable start of the Workflow name.
  End it with `-`; Kubernetes appends a unique suffix to each run.
- `target-url` must be the intentionally selected HTTPS release target.
- `keycloak-admin-secret` is the **name** of a pre-provisioned Kubernetes
  Secret in the workflow namespace. Never pass Secret values as parameters.
- `test-path` limits the run to a spec while the workflow retains required
  authentication setup. Omit this parameter to run the full suite.
- `--watch` keeps the CLI attached until the workflow reaches a terminal state.

The WorkflowTemplate is responsible for supplying shared test-account and
reporting credentials through Kubernetes Secret references. Confirm the target,
namespace, and Secret name through your private operator documentation before
submitting a run.

## ReportPortal

ReportPortal reporting is disabled unless `REPORTPORTAL_ENABLED=true`. When it
is enabled, the harness keeps the existing Playwright reporters and also uploads
test results, traces, videos, screenshots, and other Playwright attachments
through `@reportportal/agent-js-playwright`. It reports one row per test, not one
row per browser action. Each test row keeps its error, skip reason, and
attachments.

Required variables:

- `REPORTPORTAL_ENDPOINT`: the full ReportPortal API endpoint, preferably ending
  in `/api/v2` for asynchronous reporting;
- `REPORTPORTAL_PROJECT`: the destination project name;
- `REPORTPORTAL_API_KEY`: the reporter credential, supplied only through a
  secret; and
- `REPORTPORTAL_ENVIRONMENT`: the release environment attached to each launch.

Optional launch metadata:

- `REPORTPORTAL_LAUNCH` defaults to `OpenHands Cloud E2E`;
- `REPORTPORTAL_REVISION` identifies the exact tested release commit or tag; and
- `REPORTPORTAL_WORKFLOW` identifies the Argo Workflow run.

Do not pass Playwright's `--reporter` CLI option in Argo. That option replaces
this configured reporter array and would silently disable ReportPortal uploads.

## Authentication

OpenHands Cloud uses Keycloak as its identity provider, federating identities from GitHub. The harness exercises the same spec suite under two user roles so both the "returning user" and "brand-new user" paths are covered in every run.

### Credential roles

Three credential sets are required before any test run:

| Role           | Provider          | Credentials                                | Purpose                                                                                                                           |
| -------------- | ----------------- | ------------------------------------------ | --------------------------------------------------------------------------------------------------------------------------------- |
| Keycloak admin | Keycloak          | username + password                        | Administers Keycloak; creates the synthetic New User or resets its password before each run                                       |
| Super admin    | API key           | unbound superadmin API key                 | Creates orgs and provisions users via the REST API (org-management specs)                                                         |
| Returning User | GitHub (via Keycloak IdP) | username + password + optional TOTP secret | An existing federated user; exercises the full app ↔ Keycloak ↔ GitHub round-trip on every run                             |
| New User       | Keycloak (native) | Keycloak username + password + reserved e2e-only email | A synthetic account the harness creates once per instance and reuses; exercises the app's first-login onboarding path on that first run |

The New User is not federated to GitHub. At the start of a run the Keycloak admin looks up the user matching `KEYCLOAK_NEW_USER_EMAIL` and resets its password, creating the Keycloak-native user with the configured username on the first run against an instance. The user keeps one Keycloak `sub` per instance because the app's OAuth V2 login links accounts by it: a recreated user would be matched by email instead, which the app refuses once more than one account shares the email. Playwright drives Keycloak's local Sign-In form (bypassing the "Log in with GitHub" social button) and completes the app's TOS / onboarding flow when the app shows it, producing a browser session for the test projects to reuse. To exercise the first-login path again, delete the e2e account through the Super Admin API (`DELETE /api/admin/users/{user_id}`); the next run recreates it.

**Member fixture user.** A spec that needs a second person in an organization does not create one. It adds the member fixture user, `e2e-member@e2e.example.com` (`MEMBER_FIXTURE_EMAIL` in `utils/config.ts`), to its own throwaway org with `provisionUser` and acts as that user with the org-bound API key the call returns; `008-managed-key-ownership.spec.ts` does this. The account needs no credentials and never signs in through the browser. The server creates it on the first run against an instance and reuses it afterwards. To reset it, find its `user_id` with `GET /api/admin/directory/users?q=e2e-member@e2e.example.com` and delete the account through the Super Admin API (`DELETE /api/admin/users/{user_id}`); the next run recreates it. A 409 response says what still blocks the delete, for example a sandbox the user started.

### Login flows

The app has two login pages, chosen by `feature_flags.enable_oauth_v2_login` in `/api/v1/web-client/config` (the instance's **OAuth V2 login** option):

- **Legacy**: "Log in with GitHub" is a button that sends the browser straight to Keycloak, which returns to `/oauth/keycloak/callback`.
- **OAuth V2**: the page lists one link per row of `/oauth/idp-providers`. Each link goes to the app's `/oauth/{id}/login`, which redirects to Keycloak and returns through `/oauth/{id}/callback`.

Both reach Keycloak with `kc_idp_hint=github`, which skips Keycloak's own form. `setup:new-user` reads the flag and removes the hint where that flow carries it: from the Keycloak request (legacy) or from the app's `/oauth/{id}/login` redirect (OAuth V2, because Playwright cannot intercept redirect hops). `tests/014-login.spec.ts` checks each flow's login page and sign-in round trip as the New User; the describe for the flow the instance does not use is skipped and says why. Run one flow with `--grep @oauth-v1` or `--grep @oauth-v2`.

`KEYCLOAK_NEW_USER_EMAIL` **must** be under the reserved `e2e.example.com` namespace (RFC 2606 reserves `example.com`, so it can never be a real mailbox). Not `.test`: the server validates emails with pydantic `EmailStr`, which rejects special-use TLDs, so `provision-user` returns 422 for them. `.e2e.test` is still accepted for the deploy transition only. The Keycloak provisioning path refuses any address outside this namespace, and the setup itself refuses to run when `BASE_URL` resolves to the production host — writes to the production realm are only ever destructive.

### Environment variables

Deployment:

- `BASE_URL` (required) — release environment under test.

Keycloak admin (New User provisioning):

- `KEYCLOAK_REALM` — realm to administer (default: `allhands`).
- `KEYCLOAK_ADMIN_USERNAME` — admin username.
- `KEYCLOAK_ADMIN_PASSWORD` — admin password.
- `KEYCLOAK_NEW_USER_EMAIL` — email of the synthetic New User. Must be under the reserved `e2e.example.com` namespace (RFC 2606); enforced by `assertE2eOnlyEmail`.

The Keycloak server URL is derived from `BASE_URL` by prefixing the subdomain with `auth.` (e.g. `https://staging.all-hands.dev` → `https://auth.staging.all-hands.dev`).

Super admin (org management):

- `SUPER_ADMIN_API_KEY` — API key of an instance-level superadmin, used by `006-org-management.spec.ts`, `011-automations.spec.ts`, `015-automation-completed-journey.spec.ts`, `016-automation-failed-journey.spec.ts` and `017-automation-non-completed-journey.spec.ts` to create organizations and provision users directly via the REST API (outside the browser). The key must be **unbound** (no org binding) so the server resolves the target org per-request from the `X-Org-Id` header — the superadmin is not a member of the orgs it creates.

The `011-automations` suite also probes `/api/automation/v1?limit=1` for reachability and skips the whole suite when the automation subchart is not deployed on the target cluster; no additional env var is required.

`tests/015-automation-completed-journey.spec.ts` is the strict success-path journey: it uploads a deterministic script (`utils/automation-fixtures/completed_run.py`, no LLM or real credential), dispatches it with the automation page's **Run now** button, and passes only when the run ends `COMPLETED`. It then checks the run page, the run's task outcome and the conversation the run links to. Any other terminal status, or a run that never reports back within four minutes, fails the step with the lifecycle observed. It needs the same provisioning and reachability as `011-automations`.

`tests/016-automation-failed-journey.spec.ts` is its failure-path counterpart: it uploads a deterministic script (`utils/automation-fixtures/failed_run.py`) that raises a known, run-scoped error and reports it through the completion callback, dispatches it with **Run now**, and passes only when the run ends `FAILED`. It then checks that `error_detail` is exactly the expected error, that the run page and the Logs dialog show the run as failed with that error, and that the run links no conversation. `COMPLETED`, any other terminal status, or a callback that never arrives within four minutes fails the step with the lifecycle observed. It needs the same provisioning and reachability as `011-automations`.

`tests/017-automation-non-completed-journey.spec.ts` proves that no other outcome can pass the success path. It runs three deterministic scripts (`utils/automation-fixtures/stalled_run.py`, `utils/automation-fixtures/missing_callback_run.py`; no LLM or real credential) in one throwaway organization, each started with **Run now**: a run that stalls, a stalled run cancelled from the Home page's **Cancel run** menu item, and a script that exits without calling the completion callback. For each, the success assertion (`waitForRunCompleted`, polled for at most 30 seconds) must fail within that bound and report the timeout or the final status with the lifecycle it observed, and the run page must not show the run as completed. A run the test abandons while it is still active is cancelled, so no run is left running; a stalled script also stops itself after two minutes. A fixture that reaches `COMPLETED` fails the journey. It needs the same provisioning and reachability as `011-automations`.

`tests/018-agent-profile-journey.spec.ts` covers the Agent Profile journey in the actor's own workspace, under both roles. It creates a personal profile on the **Agent profiles** settings page with one runtime instruction ("Default + your instructions") that tells the agent to end every message with a run-scoped marker, sets it as the default, and starts a conversation from the home composer. It passes only when the stored profile holds the instruction, the conversation record names the profile as its launcher, the agent's own replies carry the marker (the user's prompt never mentions it), and a reload of the settings page and of the conversation shows the same state. An Agent Profile must reference a saved LLM profile and the suite provisions none, so the journey builds on the actor's active LLM profile (or its first one), which must follow instructions. It skips, with the reason in the report, when the actor has no saved LLM profile (for example when the managed LLM lives only in the account's agent settings) or when the instance's Agent Profiles page option (`feature_flags.enable_agent_profiles_page`) is off. `afterEach` restores the member's previous default, then deletes the conversations the profile launched and the profile.

`tests/019-mcp-servers.spec.ts` covers personal MCP servers on **Settings > MCP**, as the New User only. It adds a named SSE server and switches it off, then adds a second server. It passes only when, after a reload, the first server's switch is still off and the stored settings (`GET /api/v1/settings`) hold `enabled: false` for it. The servers point at the reserved `e2e.example.com` domain, and `afterEach` removes both.

Returning User (GitHub):

- `RETURNING_GITHUB_USERNAME` — **required to enable this role**; leave unset to skip the Returning User entirely.
- `RETURNING_GITHUB_PASSWORD` — required when the role is enabled.
- `RETURNING_GITHUB_TOTP_SECRET` (optional) — 2FA secret.

New User (synthetic Keycloak-native account):

- `KEYCLOAK_NEW_USER_USERNAME` — **required to enable this role**; leave unset to skip the New User (and its Keycloak provisioning) entirely.
- `KEYCLOAK_NEW_USER_PASSWORD` — required when the role is enabled. Set on the user by the Admin API and submitted through Keycloak's local login form.
- `KEYCLOAK_NEW_USER_EMAIL` — required when the role is enabled (see above). Also used by `006-org-management.spec.ts` to provision the user into a test org via the REST API.

Test fixtures (optional overrides):

- `TEST_REPO_URL` — repo used in conversations (default: `https://github.com/OpenHands/deploy`).
- `TEST_PROMPT` — prompt used in conversations (default: `Flip a coin!`).
- `TEST_ENV` — label for the environment.
- `MANAGED_KEY_E2E_MUTATION_CONFIRMED` — set to `true` only on a disposable
  install to enable the managed-key ownership scenario. It creates the test
  organization with `SUPER_ADMIN_API_KEY`, and user provisioning must be enabled.

### Storage-state files

Each role has its own setup project that logs in via GitHub and writes a Playwright storage-state file (session cookies + localStorage). These files contain session data, are ignored by Git, and must never be committed.

- `fixtures/auth.returning.json` — produced by `setup:returning`.
- `fixtures/auth.new-user.json` — produced by `setup:new-user`.

### Project topology

```text
setup:global ··▶ teardown:global (runs after everything below, also on failure)

setup:returning ──▶ setup:global
setup:new-user  ──▶ setup:global

chromium:returning ──▶ setup:returning
chromium:new-user  ──▶ setup:new-user
(and firefox / webkit variants)
```

Every `*.spec.ts` file is picked up by both the `:returning` and `:new-user` variants of each browser, so the same suite runs once per user role. A spec that tests only one role is listed in `ROLE_ONLY_SPECS` (`utils/config.ts`), and the other role's projects do not schedule it, so it never shows up as a skipped test. Specs read the active role via `runUser(testInfo)` (see `utils/config.ts`), which resolves Playwright project metadata (`project.metadata.user`) and falls back to the `AUTH_RUN_USER` env var for ad-hoc single-spec runs.

Spec filenames are numbered (`001-`, `002-`, …) because Playwright runs the files within a project in filename order. Keep the prefixes when adding a spec; a spec that must run at a particular point says why in its own header.

### Setup and teardown

The suite runs against shared, long-lived instances, so every run must leave them as it found them. Cleanup has three layers, following Playwright's [global setup and teardown](https://playwright.dev/docs/test-global-setup-teardown) projects:

| Layer | Where | Deletes | Catches |
| -- | -- | -- | -- |
| Per spec (primary) | `afterAll` / `afterEach` with a `Cleanup` (`utils/cleanup.ts`) | Exactly the IDs the spec created | Normal runs, including failed tests and retries |
| Global teardown | `teardown:global` (`tests/setup/global.teardown.ts`) | Every `e2eOrgName` org and `e2eUserEmail` user tagged with this run's ID | A spec whose own cleanup failed |
| Global setup | `setup:global` (`tests/setup/global.setup.ts`) | `e2eOrgName` orgs and `e2eUserEmail` users from other runs older than 2 hours | Runs that crashed before teardown |

Rules for specs that create data:

- Call `cleanup.defer(label, fn)` right after each create and `await cleanup.run()` in `afterAll` (or `afterEach` for per-test data). Steps run newest-first, so children are deleted before their parents. A failing step is logged and never fails the test.
- Name orgs with `e2eOrgName(label)` (`utils/org-management.ts`). It adds a timestamp and `run-<E2E_RUN_ID>`, which is how the global setup and teardown recognize leftovers. `playwright.config.ts` sets `E2E_RUN_ID` once per run, and every worker inherits it.
- Do not create a user when the member fixture user will do (see [Credential roles](#credential-roles)). A spec that has to create one, because it deletes or suspends that user, builds the address with `e2eUserEmail(label)` (`utils/org-management.ts`). The address sits under `e2e.example.com` and carries a timestamp and `run-<E2E_RUN_ID>`, which is how the global setup and teardown recognize a leftover user. Delete the user in the spec's `Cleanup` and check the response; `013-super-admin-dashboard.spec.ts` does this.
- The global sweeps need `SUPER_ADMIN_API_KEY` and the Super Admin directory API. They skip without the key, never run against production, and never fail the run. Add sweeps for other kinds of leaked data to the same two files.
- `--no-deps` skips the global setup and teardown, so a run with it cleans up only through the specs' own hooks.

### Auth behavior: `AUTH_METHOD`

- Default — each setup project logs in fresh and overwrites its storage-state file.
- `AUTH_METHOD=skip` — a setup project reuses its existing storage-state file if present, and skips login. If the file is missing the setup project fails. This is how the Argo workflow consumes pre-generated state files.

Tests that verify isolation between users require a second storage-state file through `SECONDARY_AUTH_STATE`. The Argo workflow must mount that file separately from the primary state.

### Common commands

```bash
# Both users, chromium only (primary browser)
BASE_URL=https://release-under-test.example.test npm run test:chromium

# One role across all browsers
BASE_URL=https://release-under-test.example.test npm run test:returning
BASE_URL=https://release-under-test.example.test npm run test:new-user

# Just the auth setup (both users)
BASE_URL=https://release-under-test.example.test npm run setup:auth
```

## Argo execution contract

The release workflow is responsible for:

1. Checking out the exact OpenHands-Cloud release commit or tag.
2. Setting `BASE_URL` to the environment created from that release.
3. Supplying all three credential sets (Keycloak admin, Returning User, New User) plus `KEYCLOAK_NEW_USER_EMAIL` and explicit `TEST_*` fixture values, without logging them.
4. Running from `/workspace/e2e_tests` with locked dependencies.
5. Supplying the ReportPortal settings and API-key Secret when reporting is
   enabled. Argo retains failed pod logs for failures before Playwright starts.

The harness intentionally does not infer a deployment from a branch name or default to a hosted environment.

## Layout

```text
e2e_tests/
├── fixtures/          # Generated or mounted authentication state
├── pages/             # Shared page objects
├── tests/
│   ├── setup/         # Per-role setup projects (setup-returning, setup-new-user)
│   └── *.spec.ts      # Specs run under both user roles
├── utils/             # Shared config, auth helpers, keycloak admin, test helpers
├── package-lock.json  # Locked Node dependencies
├── playwright.config.ts
└── tsconfig.json
```
