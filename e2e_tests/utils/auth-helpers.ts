import { Page, Locator, expect } from "@playwright/test";
import { generate } from "otplib";
import type { WebClientConfig } from "./billing";
import type { GitHubCredentials, NewUserCredentials } from "./config";

/**
 * Shared authentication helpers used by the per-user setup projects.
 *
 * These were extracted from the original global-setup.ts so that both the
 * Returning User and New User setup flows can reuse the same GitHub login,
 * 2FA, OAuth-authorization, device-verification, and TOS-acceptance logic.
 */

/**
 * Check whether the browser is already on an authenticated home screen.
 */
export async function checkIfAuthenticated(page: Page): Promise<boolean> {
  try {
    const homeScreen = page.getByTestId("home-screen");
    const loginPage = page.getByTestId("login-page");

    await page
      .waitForLoadState("networkidle", { timeout: 10_000 })
      .catch(() => {});

    const isOnHome = await homeScreen.isVisible().catch(() => false);
    const isOnLogin = await loginPage.isVisible().catch(() => false);

    return isOnHome && !isOnLogin;
  } catch {
    return false;
  }
}

/**
 * How the app's login page hands the browser to Keycloak, chosen by
 * ``feature_flags.enable_oauth_v2_login``:
 *
 * - ``legacy``: "Log in with GitHub" is a button whose script navigates
 *   straight to Keycloak's ``/protocol/openid-connect/auth``.
 * - ``oauth-v2``: each row of ``/oauth/idp-providers`` is a link to the app's
 *   ``/oauth/{id}/login``, which redirects to the provider's authorization
 *   URL and returns through ``/oauth/{id}/callback``.
 */
export type LoginFlow = "legacy" | "oauth-v2";

export function loginFlow(config: WebClientConfig): LoginFlow {
  return config.feature_flags?.enable_oauth_v2_login ? "oauth-v2" : "legacy";
}

/**
 * "Log in with GitHub" on the login page: a button in the legacy flow, a link
 * in the OAuth V2 flow (see ``LoginFlow``).
 */
export function githubLoginOption(page: Page): Locator {
  const name = "Log in with GitHub";
  return page
    .getByRole("button", { name })
    .or(page.getByRole("link", { name }));
}

/**
 * Click "Log in with GitHub". When the option never appears, fail with the
 * login options the page does list, so a missing GitHub provider on the
 * instance is distinguishable from a slow or broken page.
 */
export async function clickGitHubLoginOption(page: Page): Promise<void> {
  try {
    await githubLoginOption(page).click();
  } catch (error) {
    const listed = await page
      .getByRole("link", { name: /^Log in with/ })
      .or(page.getByRole("button", { name: /^Log in with/ }))
      .allInnerTexts()
      .catch(() => []);
    throw new Error(
      `"Log in with GitHub" did not appear on ${page.url()}; ` +
        `the page lists: ${listed.map((t) => t.trim()).join(", ") || "no login options"}`,
      { cause: error },
    );
  }
}

/**
 * Drive the full GitHub OAuth login flow for a set of credentials.
 *
 * Handles: the "Log in with GitHub" button, GitHub login page, 2FA (when a
 * TOTP secret is provided), OAuth authorization, and device verification.
 */
export async function authenticateWithGitHub(
  page: Page,
  creds: GitHubCredentials,
): Promise<void> {
  console.log("Starting GitHub authentication...");

  // Check if we're already on GitHub (user was redirected because their GitHub
  // session expired while Keycloak session is still valid)
  const currentUrl = page.url();
  if (currentUrl.includes("github.com")) {
    console.log(
      "Already on GitHub page (Keycloak valid, GitHub session expired)",
    );
  } else {
    await clickGitHubLoginOption(page);

    // Wait for redirect - could be GitHub.com, home page, or accept-tos
    // If user is already logged into Keycloak, they may be redirected back to the app
    await page.waitForURL(
      (url) => {
        const urlString = url.toString();
        return (
          urlString.includes("github.com") ||
          urlString.includes("/accept-tos") ||
          // Check if redirected back to home (no login/keycloak in URL)
          (!urlString.includes("keycloak") && !urlString.includes("/login"))
        );
      },
      { timeout: 30_000 },
    );
  }

  // If redirected to accept-tos, handle TOS acceptance
  const urlAfterRedirect = page.url();
  if (urlAfterRedirect.includes("/accept-tos")) {
    console.log("Redirected to accept-tos page, handling TOS acceptance...");
    await handleTOSAcceptance(page);
    console.log("TOS acceptance completed");
    return;
  }

  // If redirected to home page (already authenticated via Keycloak session)
  if (!urlAfterRedirect.includes("github.com")) {
    console.log("Already authenticated via Keycloak session");
    return;
  }

  // Username and password - Github may actually jump over this step but
  // still require 2FA or authorization
  if (urlAfterRedirect.includes("/login?")) {
    await handleGithubLoginPage(page, creds.username, creds.password);
  }

  // Handle potential 2FA
  if (creds.totpSecret) {
    await handle2FA(page, creds.totpSecret);
  }

  // GitHub may interrupt with a one-time "verify your 2FA settings" reminder
  // between 2FA and the OAuth grant; dismiss it so the authorize form renders.
  await dismissTwoFactorReminder(page);

  // Handle OAuth authorization if needed
  await handleOAuthAuthorization(page);

  console.log("GitHub authentication flow completed");
}

interface IdpHintStrip {
  requestsRouted: number;
  stripped: boolean;
}

/**
 * Legacy flow: the login button navigates straight to Keycloak's
 * ``/protocol/openid-connect/auth``, so strip the hint from that request.
 * Everything else (client_id, redirect_uri, state, PKCE) is left untouched,
 * so the eventual callback still passes the app's state validation.
 *
 * Uses ``route.fallback`` rather than ``route.continue`` so any
 * previously-registered handler (unit-test fixtures, cross-cutting fixtures
 * added by the caller) still runs — ``route.continue`` sends the request
 * straight to the network and would short-circuit them.
 *
 * The ``**`` glob matches the auth host regardless of environment
 * (staging vs. self-hosted vs. an explicit AUTH_BASE_URL).
 */
async function stripIdpHintFromKeycloakRequest(
  page: Page,
): Promise<IdpHintStrip> {
  const hint: IdpHintStrip = { requestsRouted: 0, stripped: false };
  await page.route(
    "**/realms/*/protocol/openid-connect/auth**",
    async (route) => {
      hint.requestsRouted += 1;
      const url = new URL(route.request().url());
      if (!url.searchParams.has("kc_idp_hint")) {
        await route.fallback();
        return;
      }
      url.searchParams.delete("kc_idp_hint");
      hint.stripped = true;
      await route.fallback({ url: url.toString() });
    },
  );
  return hint;
}

/**
 * OAuth V2 flow: the login link goes to the app's ``/oauth/{id}/login``,
 * which redirects to Keycloak with the hint. Playwright does not route
 * redirect hops, so the Keycloak request cannot be rewritten; instead fetch
 * the app's redirect and strip the hint from its ``Location``. The app keeps
 * its OAuth state in the ``state`` query parameter, which is left untouched.
 *
 * ``route.fetch`` sends the request to the network, bypassing handlers
 * registered before this one; that is the only way to read the real redirect.
 */
async function stripIdpHintFromAppRedirect(page: Page): Promise<IdpHintStrip> {
  const hint: IdpHintStrip = { requestsRouted: 0, stripped: false };
  await page.route(
    (url) => /^\/oauth\/[^/]+\/login$/.test(url.pathname),
    async (route) => {
      hint.requestsRouted += 1;
      const response = await route.fetch({ maxRedirects: 0 });
      const { location } = response.headers();
      if (!location) {
        await route.fulfill({ response });
        return;
      }
      const target = new URL(location, route.request().url());
      if (!target.searchParams.has("kc_idp_hint")) {
        await route.fulfill({ response });
        return;
      }
      target.searchParams.delete("kc_idp_hint");
      hint.stripped = true;
      await route.fulfill({
        response,
        headers: { ...response.headers(), location: target.toString() },
      });
    },
  );
  return hint;
}

/**
 * Drive Keycloak's local username/password login form for a synthetic
 * Keycloak-native user.
 *
 * The new-user setup project creates a fresh, non-federated user in the
 * ``allhands`` realm via the Keycloak Admin API and then calls this helper to
 * establish a browser session as that user. GitHub is deliberately not
 * involved: driving the real OAuth flow against github.com is what made the
 * previous new-user setup fragile (see the commit history of
 * ``dismissTwoFactorReminder``), and the returning-user path already covers
 * the app ↔ Keycloak ↔ GitHub round-trip.
 *
 * The Keycloak login page renders a native Sign-In form alongside the
 * "Log in with GitHub" social button; this helper fills the native form's
 * ``#username`` / ``#password`` inputs (Keycloak stable ids) and submits.
 *
 * Both login flows reach Keycloak with ``kc_idp_hint=github``, which makes
 * Keycloak redirect straight to GitHub and skip its own form. The helper
 * removes the hint; ``flow`` says which request carries it (see
 * ``LoginFlow``).
 */
export async function loginWithKeycloakPassword(
  page: Page,
  creds: NewUserCredentials,
  flow: LoginFlow,
): Promise<void> {
  console.log(`Starting Keycloak-native login for new user (${flow} flow)...`);

  const hint =
    flow === "legacy"
      ? await stripIdpHintFromKeycloakRequest(page)
      : await stripIdpHintFromAppRedirect(page);

  await clickGitHubLoginOption(page);

  // With the hint stripped Keycloak renders its own Sign-In form. The input
  // ids are stable across Keycloak versions (they come from the built-in
  // ``login.ftl`` template).
  const usernameField = page.locator("#username");
  const passwordField = page.locator("#password");
  const signInButton = page.locator("#kc-login");

  try {
    await usernameField.waitFor({ state: "visible", timeout: 30_000 });
  } catch (error) {
    // Keycloak sends the browser to GitHub when the hint is not stripped
    // (e.g. ``flow`` does not match the app's login flow) or when the realm
    // redirects to an identity provider by default. Name which case this is.
    throw new Error(
      `Keycloak's login form did not appear (${flow} login flow); the ` +
        `browser is on ${new URL(page.url()).host}. Login requests routed: ` +
        `${hint.requestsRouted}; kc_idp_hint stripped: ${hint.stripped}.`,
      { cause: error },
    );
  }
  // This realm is email-as-username (``registrationEmailAsUsername`` in
  // ``allhands-realm-github-provider.json.tmpl``), so the login identifier is
  // the email; a bare username is ``user_not_found``.
  await usernameField.fill(creds.email);
  await passwordField.fill(creds.password);
  await signInButton.click();

  // A rejected login otherwise burns the 60s navigation wait in
  // ``completeLoginAndOnboard``. Success leaves Keycloak's ``/realms/`` pages;
  // failure re-renders the form with this error.
  const invalidCredsError = page.getByText(/invalid username or password/i);
  const outcome = await Promise.race([
    page
      .waitForURL((url) => !url.toString().includes("/realms/"), {
        timeout: 30_000,
      })
      .then(() => "left-keycloak" as const)
      .catch(() => "timeout" as const),
    invalidCredsError
      .waitFor({ state: "visible", timeout: 30_000 })
      .then(() => "invalid-credentials" as const)
      .catch(() => "no-error" as const),
  ]);

  if (outcome === "invalid-credentials") {
    throw new Error(
      `Keycloak rejected the new-user login for "${creds.email}" ` +
        `("Invalid username or password"). The allhands realm uses ` +
        `email-as-username (registrationEmailAsUsername=true, ` +
        `loginWithEmailAllowed=false), so the account's login identifier is ` +
        `its email. Verify the user was created and that its email matches ` +
        `KEYCLOAK_NEW_USER_EMAIL.`,
    );
  }

  console.log("Keycloak-native login form submitted.");
}

/**
 * URLs that count as "onboarding in progress" — pages the app redirects to
 * for first-time users before they reach the home screen.
 */
const ONBOARDING_PATHS = ["/accept-tos", "/onboarding"];

/**
 * True on the first-install wizard, where the server sends an instance's first
 * Super Admin after sign-in. Only the path is matched: GitHub's
 * `/apps/<slug>/installations` pages must not count.
 */
function isInstallWizardUrl(urlString: string): boolean {
  const { pathname } = new URL(urlString);
  return pathname === "/install" || pathname.startsWith("/install/");
}

/** True if the URL is one of the onboarding-intermediate pages. */
function isOnboardingUrl(urlString: string): boolean {
  return (
    ONBOARDING_PATHS.some((p) => urlString.includes(p)) ||
    isInstallWizardUrl(urlString)
  );
}

/**
 * URL predicate for a "settled" post-redirect destination: either an
 * onboarding-intermediate page (accept-tos, onboarding form) or the final
 * app URL with no intermediate auth/redirect hosts left in the chain.
 *
 * Only the host and path are checked: the app lands on e.g.
 * `/canvas?login_method=github`, whose query must not read as a login page.
 */
export function isSettledAppUrl(
  urlString: string,
  allowOnboarding: boolean,
): boolean {
  if (allowOnboarding && isOnboardingUrl(urlString)) {
    return true;
  }
  const url = new URL(urlString);
  const hostAndPath = `${url.host}${url.pathname}`;
  return (
    !hostAndPath.includes("github.com") &&
    !hostAndPath.includes("login") &&
    !hostAndPath.includes("keycloak") &&
    !hostAndPath.includes("/realms/") &&
    !hostAndPath.includes("sessions/verified-device") &&
    !isOnboardingUrl(urlString)
  );
}

/**
 * Origin, path and query parameter names of a URL. Query values are dropped
 * because redirect URLs can carry OAuth codes and state.
 */
function describeUrlWithoutValues(urlString: string): string {
  const url = new URL(urlString);
  const keys = [...url.searchParams.keys()];
  const query = keys.length ? ` (query keys: ${keys.join(", ")})` : "";
  return `${url.origin}${url.pathname}${query}`;
}

async function waitForSettledAppUrl(
  page: Page,
  allowOnboarding: boolean,
): Promise<void> {
  try {
    await page.waitForURL(
      (url) => isSettledAppUrl(url.toString(), allowOnboarding),
      { timeout: 60_000 },
    );
  } catch (error) {
    throw new Error(
      `Login redirect did not settle on the app; last URL was ` +
        `${describeUrlWithoutValues(page.url())}`,
      { cause: error },
    );
  }
}

/**
 * Complete the login and onboarding flow after GitHub authentication.
 *
 * Drives the post-OAuth redirect chain (GitHub → Keycloak → app) through any
 * onboarding steps that first-time users encounter — Terms of Service
 * acceptance and the onboarding form (org name + domain) — then asserts the
 * app home screen is visible.
 *
 * Works for both users who have already onboarded (redirect straight to the
 * app) and those who need onboarding (redirect to /accept-tos and/or
 * /onboarding first).
 *
 * @param userIdentifier Used to name the org/domain in the onboarding form
 *   (analytics-only fields). Typically the GitHub username.
 */
export async function completeLoginAndOnboard(
  page: Page,
  userIdentifier?: string,
): Promise<void> {
  // Phase 1: wait for the redirect chain to settle on either an onboarding
  // page (TOS or form) or the final app URL (already onboarded). The
  // onboarding paths are matched explicitly here so the onboarding handlers
  // run before the final-URL wait — otherwise waitForURL would resolve on
  // /accept-tos or /onboarding (neither contains the excluded substrings) and
  // skip the onboarding steps.
  await waitForSettledAppUrl(page, true);

  // Phase 2: run onboarding steps. TOS and the onboarding form may appear in
  // sequence — loop until we're past both. A step can start another redirect
  // chain (TOS → Keycloak offline token → /install), so settle again after
  // each one before checking where we are.
  while (isOnboardingUrl(page.url())) {
    await runOnboardingSteps(page, userIdentifier);
    await waitForSettledAppUrl(page, true);
  }

  // Phase 3: wait for the final app URL (no intermediate auth hosts, no
  // onboarding pages) and assert the home screen is visible.
  await waitForSettledAppUrl(page, false);

  try {
    await expect(page.getByTestId("home-screen")).toBeVisible({
      timeout: 30_000,
    });
  } catch (error) {
    const pageText = (await page.locator("body").innerText()).slice(0, 300);
    throw new Error(
      `Home screen did not appear on ${describeUrlWithoutValues(page.url())}; ` +
        `page text: ${JSON.stringify(pageText)}`,
      { cause: error },
    );
  }
}

/**
 * Run the onboarding step the user is currently on.
 *
 * Dispatches to the TOS handler or the onboarding-form handler based on the
 * current URL, or leaves the first-install wizard. Each handler completes its
 * step and waits for the page to navigate to the next destination (another
 * onboarding step or the app).
 */
async function runOnboardingSteps(
  page: Page,
  userIdentifier?: string,
): Promise<void> {
  if (isInstallWizardUrl(page.url())) {
    // The wizard stays pending on the server, so 012-first-install.spec.ts
    // can walk it. The app home does not send the user back to /install.
    console.log("Onboarding: leaving the first-install wizard for its spec...");
    await page.goto("/");
    return;
  }

  if (page.url().includes("/accept-tos")) {
    console.log("Onboarding: accepting Terms of Service...");
    await handleTOSAcceptance(page);
    return;
  }

  if (page.url().includes("/onboarding")) {
    await handleOnboardingForm(page, userIdentifier);
  }
}

/**
 * Fill the onboarding form (org name + domain, then any subsequent steps)
 * and submit it. After submission the app redirects to "/" or "/canvas".
 *
 * The onboarding form for self-hosted deployments has three steps:
 *   1. Org name + domain (text inputs — analytics-only, named after the e2e user)
 *   2. Org size (single select — we pick "solo")
 *   3. Use case (multi select — we pick the first option)
 *
 * Each step is advanced by clicking the Next/Finish button in step-actions.
 * Between intermediate steps the form uses React state changes (not URL
 * changes), so we detect step transitions by waiting for the current step's
 * identifying element to disappear rather than waiting for a URL change.
 * Only the final "Finish" click causes a real navigation.
 */
async function handleOnboardingForm(
  page: Page,
  userIdentifier?: string,
): Promise<void> {
  console.log("Onboarding: filling onboarding form...");

  const orgName = userIdentifier || "openhands-e2e";
  const orgDomain = `${orgName}.e2e.test`;

  // Drive each step until the form submits and the page navigates away from
  // /onboarding (redirects to "/" or "/canvas").
  while (page.url().includes("/onboarding")) {
    // Only wait for the onboarding form while still on /onboarding. An
    // already-onboarded user may be routed through /onboarding briefly
    // before the app client-side redirects to "/" or "/canvas"; in that
    // case the form never renders, so race the selector wait against that
    // navigation and bail out when the URL moves off /onboarding.
    const onForm = await Promise.race([
      page
        .getByTestId("onboarding-form")
        .waitFor({ state: "visible", timeout: 15_000 })
        .then(() => true)
        .catch(() => false),
      page
        .waitForURL((url) => !url.toString().includes("/onboarding"), {
          timeout: 15_000,
        })
        .then(() => false)
        .catch(() => false),
    ]);

    if (!onForm) {
      console.log("Onboarding form skipped; already onboarded.");
      return;
    }

    // Identify the current step by an element unique to it, so we can detect
    // when React swaps in the next step (the element becomes hidden).
    const orgNameInput = page.getByTestId("form-input-org_name");
    const isOrgNameStep = await orgNameInput.isVisible().catch(() => false);

    /** Element that disappears when this step advances to the next. */
    let stepIdentifier: Locator;
    /** Elements to interact with on the current step. */
    let fillAction: () => Promise<void>;

    if (isOrgNameStep) {
      // Step 1: org name + domain text inputs.
      stepIdentifier = orgNameInput;
      fillAction = async () => {
        await orgNameInput.fill(orgName);
        await page.getByTestId("form-input-org_domain").fill(orgDomain);
      };
    } else {
      // Step 2+: single/multi-select steps. For org size, select "solo".
      // For any remaining select step, pick the first available option.
      const soloOption = page.getByTestId("step-option-solo");
      const isOrgSizeStep = await soloOption.isVisible().catch(() => false);

      if (isOrgSizeStep) {
        stepIdentifier = soloOption;
        fillAction = async () => {
          await soloOption.click();
        };
      } else {
        const firstOption = page
          .getByTestId("step-content")
          .locator('button[data-testid^="step-option-"]')
          .first();
        stepIdentifier = firstOption;
        fillAction = async () => {
          await firstOption.click();
        };
      }
    }

    await fillAction();

    // Click the primary action button (Next or Finish).
    const actionButton = page
      .getByTestId("step-actions")
      .getByRole("button", { name: /^(next|finish)$/i });
    await actionButton.click();

    // Detect step transition without a 30 s URL-wait timeout:
    //  - Intermediate step: React swaps the step content → the step's
    //    identifier element becomes hidden almost instantly.
    //  - Final step: the form submits → real navigation changes the URL
    //    away from /onboarding.
    // Race both signals so whichever fires first resolves immediately.
    await Promise.race([
      stepIdentifier.waitFor({ state: "hidden", timeout: 30_000 }),
      page.waitForURL((url) => !url.toString().includes("/onboarding"), {
        timeout: 30_000,
      }),
    ]).catch(() => {});
  }

  console.log("Onboarding form completed.");
}

/**
 * Handle the Terms of Service acceptance dialog if it appears.
 *
 * After OAuth redirects back to the app, first-time users see a dialog with
 * an "I accept the terms of service" checkbox and a Continue button.
 */
export async function handleTOSAcceptance(page: Page): Promise<void> {
  await page
    .waitForLoadState("networkidle", { timeout: 10_000 })
    .catch(() => {});

  // Click the "I accept the terms of service" checkbox
  const tosCheckbox = page.getByRole("checkbox", {
    name: /accept the terms of service/i,
  });
  await tosCheckbox.waitFor({ state: "visible", timeout: 10_000 });
  await tosCheckbox.click();

  // Click the Continue button
  const continueButton = page.getByRole("button", { name: /continue/i });
  await continueButton.click();

  // Wait for redirect away from the TOS page/dialog
  await page.waitForURL((url) => !url.toString().includes("/accept-tos"), {
    timeout: 30_000,
  });
}

/**
 * Handle the GitHub login page (username + password).
 */
async function handleGithubLoginPage(
  page: Page,
  username: string,
  password: string,
): Promise<void> {
  console.log("Reached Github Login Page...");

  const usernameField = page.locator('input[name="login"]');
  const passwordField = page.locator('input[name="password"]');

  await usernameField.waitFor({ state: "visible", timeout: 10_000 });

  await usernameField.fill(username);
  await passwordField.fill(password);

  // Submit the form
  await page.locator('input[type="submit"][value="Sign in"]').click();
}

const TOTP_WINDOW_SECONDS = 30;
const TOTP_SAFE_OFFSET_SECONDS = 5;
const TOTP_AUTO_SUBMIT_WAIT_MS = 10_000;
const TOTP_ATTEMPTS = 2;

/**
 * Handle GitHub 2FA if enabled.
 *
 * GitHub rejects TOTP codes that have already been used within the same
 * 30-second window. Two things can resubmit a spent code: a Playwright retry
 * that re-runs the whole login flow, and a Verify click on a form GitHub's own
 * script already auto-submitted. We avoid the first by waiting for a fresh
 * TOTP window before generating a code, and the second by giving the
 * auto-submit time to land before clicking. If GitHub still reports the code
 * as spent, we retry once with a code from the next window.
 */
export async function handle2FA(page: Page, totpSecret: string): Promise<void> {
  // Check if 2FA page appears
  const otpField = page.locator('input[name="app_otp"]');
  const isOtpVisible = await otpField
    .waitFor({ state: "visible", timeout: 5_000 })
    .then(() => true)
    .catch(() => false);

  if (isOtpVisible) {
    console.log("2FA required, generating TOTP code...");

    let settled = false;
    for (let attempt = 1; attempt <= TOTP_ATTEMPTS && !settled; attempt++) {
      const accepted = await submitTotpCode(page, otpField, totpSecret);
      // The 2FA reminder page shares this URL, so no code field means the code was accepted.
      settled = accepted || !(await otpField.isVisible());
      if (!settled && attempt < TOTP_ATTEMPTS) {
        console.log("2FA code not accepted, retrying in the next window...");
        await waitForNextTotpWindow();
      }
    }
    if (!settled) {
      throw new Error(
        `GitHub did not accept the 2FA code after ${TOTP_ATTEMPTS} attempts; ` +
          `last URL was ${describeUrlWithoutValues(page.url())}`,
      );
    }
  }

  // Handle potential device verification page after 2FA
  await handleDeviceVerification(page);
}

/**
 * Enter a TOTP code and submit it. Returns true once the page leaves the
 * two-factor URL.
 */
async function submitTotpCode(
  page: Page,
  otpField: Locator,
  totpSecret: string,
): Promise<boolean> {
  // The two-factor page lives at /sessions/two-factor (e.g.
  // /sessions/two-factor/app), so key the wait on that path.
  const leftTwoFactorPage = () =>
    page
      .waitForURL((url) => !url.toString().includes("/sessions/two-factor"), {
        timeout: TOTP_AUTO_SUBMIT_WAIT_MS,
      })
      .then(() => true)
      .catch(() => false);

  await waitForFreshTotpWindow();
  await otpField.fill(await generateTOTP(totpSecret));

  // GitHub's JS usually auto-submits the form after the code is filled.
  if (await leftTwoFactorPage()) {
    return true;
  }

  // Clicking Verify only helps while the code is unsubmitted. A spent code
  // stays on the page with an error, and the 2FA reminder page has no field.
  if (
    !(await otpField.isVisible()) ||
    (await page.getByText(/already been used or is too old/i).isVisible())
  ) {
    return false;
  }

  console.log("2FA page did not auto-navigate, clicking Verify...");
  await page.getByRole("button", { name: "Verify" }).click();
  return leftTwoFactorPage();
}

/**
 * Wait until the next 30-second TOTP window, plus the safe offset, so the next
 * generated code differs from one that was already spent.
 */
async function waitForNextTotpWindow(): Promise<void> {
  const secondsIntoWindow = Math.floor(Date.now() / 1000) % TOTP_WINDOW_SECONDS;
  const waitMs =
    (TOTP_WINDOW_SECONDS - secondsIntoWindow + TOTP_SAFE_OFFSET_SECONDS) * 1000;
  await new Promise((resolve) => setTimeout(resolve, waitMs));
}

/**
 * Wait until we're in a fresh TOTP window (at least 5 seconds into a new
 * 30-second period). This prevents "code already used" errors on retries.
 */
async function waitForFreshTotpWindow(): Promise<void> {
  const now = Date.now();
  const epochSeconds = Math.floor(now / 1000);
  const secondsIntoWindow = epochSeconds % TOTP_WINDOW_SECONDS;

  if (secondsIntoWindow < TOTP_SAFE_OFFSET_SECONDS) {
    const waitMs = (TOTP_SAFE_OFFSET_SECONDS - secondsIntoWindow) * 1000;
    console.log(
      `Waiting ${waitMs}ms for a fresh TOTP window (currently ${secondsIntoWindow}s into window)...`,
    );
    await new Promise((resolve) => setTimeout(resolve, waitMs));
  }
}

/**
 * Handle GitHub device verification if required.
 * GitHub may redirect to /sessions/verified-device in some cases.
 */
async function handleDeviceVerification(page: Page): Promise<void> {
  const currentUrl = page.url();
  if (!currentUrl.includes("sessions/verified-device")) {
    return;
  }

  console.log("Device verification required...");

  const continueButton = page.locator('button[type="submit"]');
  await continueButton.waitFor({ state: "visible", timeout: 10_000 });
  await continueButton.click();
}

/**
 * Generate a TOTP code from a secret.
 */
async function generateTOTP(secret: string): Promise<string> {
  const guardrails = {
    // Had to override this because otp lib insists it is unsafe but github uses it
    MIN_SECRET_BYTES: 10,
    MAX_SECRET_BYTES: 64,
    MIN_PERIOD: 1,
    MAX_PERIOD: 3600,
    MAX_COUNTER: Number.MAX_SAFE_INTEGER,
    MAX_WINDOW: 99,
  };
  const token = await generate({ secret, guardrails });
  return token;
}

/**
 * Dismiss GitHub's "Verify your two-factor authentication (2FA) settings"
 * reminder if it is shown.
 *
 * GitHub interrupts the login flow (page `/sessions/two-factor`) with a
 * one-time reminder to verify recently configured 2FA credentials, offering
 * "Verify 2FA now" or "skip 2FA verification (we'll remind you again
 * tomorrow)". It sits between 2FA entry and the OAuth authorize page, so
 * leaving it up means the authorize form never renders and the grant stalls.
 * We click "skip": it resumes the interrupted navigation and, unlike "Verify
 * 2FA now", needs no extra TOTP entry, so it is safe to repeat every run.
 *
 * Returns true when the reminder was found and dismissed; false (no-op) when
 * it is not shown.
 */
export async function dismissTwoFactorReminder(page: Page): Promise<boolean> {
  const skip = page.getByRole("button", { name: "skip 2FA verification" });
  const shown = await skip
    .waitFor({ state: "visible", timeout: 3_000 })
    .then(() => true)
    .catch(() => false);
  if (!shown) {
    return false;
  }
  console.log(
    'Dismissing GitHub "verify your 2FA settings" reminder (skip)...',
  );
  await skip.click();
  // Skipping resumes the interrupted flow; wait for GitHub to leave the
  // reminder page before the caller continues.
  await page
    .waitForURL((url) => !url.toString().includes("/sessions/two-factor"), {
      timeout: 15_000,
    })
    .catch(() => {});
  return true;
}

/** URL prefix of GitHub's OAuth authorize page. */
const OAUTH_AUTHORIZE_URL_PREFIX = "https://github.com/login/oauth/authorize";

/** Overall budget for completing the OAuth authorization grant. */
const OAUTH_AUTHORIZE_TIMEOUT_MS = 30_000;

/**
 * Submit the GitHub OAuth authorize form from within the page.
 *
 * The authorize page's Authorize button is kept disabled by GitHub's
 * clickjacking protection (it requires document.hasFocus(), which never
 * resolves in headless Playwright), so we grant access by submitting the
 * authorize form directly. The form carries all the server-rendered hidden
 * fields (client_id, redirect_uri, state, scope); we only set authorize=1.
 *
 * Returns "submitted" when the form was found and submitted, or "missing"
 * when no authorize form is present in the DOM yet. A first-time consent
 * page can render the form a beat after the URL changes, so "missing" is a
 * retryable state — not proof that GitHub already redirected.
 */
async function submitAuthorizeForm(
  page: Page,
): Promise<"submitted" | "missing"> {
  return page.evaluate(() => {
    // Prefer the exact relative action GitHub renders, then fall back to a
    // looser match (absolute action, or any form carrying the authorize
    // control) so a first-time-grant page variant is still handled.
    const form =
      document.querySelector<HTMLFormElement>(
        'form[action="/login/oauth/authorize"]',
      ) ??
      document.querySelector<HTMLFormElement>(
        'form[action*="/login/oauth/authorize"]',
      ) ??
      Array.from(document.querySelectorAll<HTMLFormElement>("form")).find((f) =>
        f.querySelector('button[name="authorize"], input[name="authorize"]'),
      ) ??
      null;
    if (!form) {
      return "missing";
    }
    let input = form.querySelector<HTMLInputElement>('input[name="authorize"]');
    if (!input) {
      input = document.createElement("input");
      input.type = "hidden";
      input.name = "authorize";
      form.appendChild(input);
    }
    input.value = "1";
    form.submit();
    return "submitted";
  });
}

/**
 * Handle the OAuth authorization prompt if it appears.
 *
 * After 2FA, GitHub either lands on the OAuth authorize page (app not yet
 * authorized for this account — the first-time / new-user path) or redirects
 * straight back to the app (app already authorized — the returning-user
 * path).
 *
 * For a new user whose account has no standing grant, GitHub renders the
 * first-time consent page and the authorize form can appear slightly after
 * the URL settles. The previous implementation submitted the form once and,
 * if it was not yet present, assumed GitHub had "already redirected" and
 * returned — leaving the browser stranded on the authorize page, so the
 * downstream `completeLoginAndOnboard` wait timed out with a misleading
 * stack. Instead, retry until the grant actually completes (the page leaves
 * the authorize URL) and fail loudly with context if it never does.
 */
export async function handleOAuthAuthorization(
  page: Page,
  options: { timeoutMs?: number } = {},
): Promise<void> {
  const timeoutMs = options.timeoutMs ?? OAUTH_AUTHORIZE_TIMEOUT_MS;
  // Wait for navigation to a stable destination: either the OAuth authorize
  // page (app not yet authorized) or a non-GitHub URL (redirected back to
  // the app). Using a positive condition avoids matching intermediate
  // redirect URLs in the GitHub → Keycloak → app chain.
  await page
    .waitForURL(
      (url) => {
        const urlString = url.toString();
        return (
          urlString.startsWith(OAUTH_AUTHORIZE_URL_PREFIX) ||
          !urlString.includes("github.com")
        );
      },
      { timeout: 30_000 },
    )
    .catch(() => {});

  // If we're not on the OAuth authorize page, GitHub skipped it (the app was
  // previously authorized) and redirected straight back to the app.
  if (!page.url().startsWith(OAUTH_AUTHORIZE_URL_PREFIX)) {
    console.log("No OAuth authorization page shown (redirected back to app).");
    return;
  }

  console.log("On OAuth authorization page, granting access...");

  // Retry submitting the authorize form until the grant completes: success is
  // defined as GitHub leaving the authorize URL, not merely "form submitted"
  // (a first-time consent page can re-render, and a submit can race the DOM).
  const deadline = Date.now() + timeoutMs;
  let attempt = 0;
  while (Date.now() < deadline) {
    // Grant is done once GitHub has taken us off the authorize page.
    if (!page.url().startsWith(OAUTH_AUTHORIZE_URL_PREFIX)) {
      console.log("OAuth authorization complete (left authorize page).");
      return;
    }

    attempt += 1;
    let result: "submitted" | "missing" | "navigated";
    try {
      result = await submitAuthorizeForm(page);
    } catch (e) {
      // "Execution context was destroyed" means form.submit() triggered a
      // navigation while page.evaluate was running — the grant went through.
      if (String(e).includes("Execution context was destroyed")) {
        result = "navigated";
      } else {
        throw e;
      }
    }

    if (result === "submitted" || result === "navigated") {
      console.log(`OAuth authorize form submitted (attempt ${attempt}).`);
      // Wait for GitHub to redirect away from the authorize page.
      await page
        .waitForURL(
          (url) => !url.toString().startsWith(OAUTH_AUTHORIZE_URL_PREFIX),
          {
            timeout: 15_000,
          },
        )
        .catch(() => {});
      if (!page.url().startsWith(OAUTH_AUTHORIZE_URL_PREFIX)) {
        console.log("OAuth authorization complete.");
        return;
      }
      // Still on the authorize page — pause briefly, then retry.
      await page.waitForTimeout(1_000);
    } else {
      // No authorize form yet. GitHub may be showing its one-time "verify your
      // 2FA settings" reminder in place of the grant; dismiss it and retry
      // straight away. Otherwise give the consent form a moment to render
      // before the next attempt.
      const dismissedReminder = await dismissTwoFactorReminder(page);
      if (!dismissedReminder) {
        await page.waitForTimeout(1_000);
      }
    }
  }

  throw new Error(
    `OAuth authorization did not complete: still on ${page.url()} after ` +
      `${Math.round(timeoutMs / 1000)}s. GitHub did not redirect back to ` +
      "the app after submitting the authorize form (the new-user first-time " +
      "consent page may not have been granted).",
  );
}
