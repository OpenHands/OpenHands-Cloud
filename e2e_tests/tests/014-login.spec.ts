import {
  test,
  expect,
  type APIRequestContext,
  type Page,
} from "@playwright/test";

import {
  completeLoginAndOnboard,
  loginFlow,
  loginWithKeycloakPassword,
  type LoginFlow,
} from "../utils/auth-helpers";
import { fetchWebClientConfig } from "../utils/billing";
import { newUserCredentials, runUser, superAdminApiKey } from "../utils/config";

/**
 * Login page and sign-in round trip, once per login flow.
 *
 * The app has two login flows, chosen by `feature_flags.enable_oauth_v2_login`
 * (see `LoginFlow` in `utils/auth-helpers.ts`). Each describe below covers one
 * and skips on an instance running the other, so a run's report shows which
 * flow it exercised.
 *
 * Both sign in from a signed-out browser as the New User through Keycloak's
 * native form, so GitHub is not involved. The setup project has already
 * onboarded that user, so sign-in lands on the home screen.
 */

interface IdpProvider {
  id: number;
  title: string;
}

const GITHUB_LOGIN = "Log in with GitHub";

test.use({ storageState: { cookies: [], origins: [] } });

async function skipUnlessFlow(
  request: APIRequestContext,
  flow: LoginFlow,
): Promise<void> {
  const actual = loginFlow(await fetchWebClientConfig(request));
  test.skip(
    actual !== flow,
    `the instance uses the ${actual} login flow (feature_flags.enable_oauth_v2_login)`,
  );
}

/** Paths of the app-origin top-level navigations, redirect hops included. */
function recordAppNavigations(page: Page, appOrigin: string): string[] {
  const paths: string[] = [];
  page.on("request", (request) => {
    if (
      !request.isNavigationRequest() ||
      request.frame() !== page.mainFrame()
    ) {
      return;
    }
    const url = new URL(request.url());
    if (url.origin === appOrigin) {
      paths.push(url.pathname);
    }
  });
  return paths;
}

interface RecordedLogin {
  first_login_at: string | null;
  last_login_at: string | null;
}

interface UserUsagePage {
  items: Array<RecordedLogin & { user_id: string }>;
  has_more: boolean;
}

/** The server sends naive UTC timestamps; read them as UTC. */
function parseUtc(timestamp: string | null): Date {
  expect(timestamp, "login timestamp").toBeTruthy();
  const value = timestamp as string;
  return new Date(/(Z|[+-]\d\d:\d\d)$/.test(value) ? value : `${value}Z`);
}

/**
 * The signed-in user's login timestamps, from the first of their orgs whose
 * ``GET /api/organizations/{org_id}/conversations/user-usage`` lists them.
 * The report lists only users with conversations in the org, and the user
 * may hold only the member role there, so it is read with the Super Admin key.
 */
async function lastRecordedLogin(
  page: Page,
  baseURL: string,
): Promise<RecordedLogin> {
  const orgsResponse = await page.request.get("/api/organizations");
  expect(orgsResponse.ok()).toBe(true);
  const { items: orgs, current_org_id: currentOrgId } =
    (await orgsResponse.json()) as {
      items: Array<{ id: string }>;
      current_org_id: string | null;
    };
  expect(currentOrgId, "current_org_id").toBeTruthy();
  const meResponse = await page.request.get(
    `/api/organizations/${currentOrgId}/me`,
  );
  expect(meResponse.ok()).toBe(true);
  const { user_id: userId } = (await meResponse.json()) as { user_id: string };

  const headers = { Authorization: `Bearer ${superAdminApiKey()}` };
  for (const org of orgs) {
    for (let offset = 0; ; ) {
      const url = new URL(
        `api/organizations/${org.id}/conversations/user-usage`,
        baseURL,
      );
      url.searchParams.set("limit", "2000");
      url.searchParams.set("offset", String(offset));
      const response = await fetch(url, { headers });
      expect(response.ok, `user-usage for org ${org.id}`).toBe(true);
      const usage = (await response.json()) as UserUsagePage;
      const row = usage.items.find((item) => item.user_id === userId);
      if (row) {
        return row;
      }
      if (!usage.has_more) {
        break;
      }
      offset += usage.items.length;
    }
  }
  throw new Error(
    `no org usage report lists user ${userId}; checked ${orgs.length} orgs`,
  );
}

test.describe("legacy login @login @oauth-v1", () => {
  test.beforeEach(async ({ request }, testInfo) => {
    test.skip(runUser(testInfo) !== "new-user", "new-user role only");
    await skipUnlessFlow(request, "legacy");
  });

  test("GitHub button goes straight to Keycloak and signs in", async ({
    page,
  }) => {
    const creds = newUserCredentials();
    await page.goto("/");
    await expect(page.getByRole("button", { name: GITHUB_LOGIN })).toBeVisible({
      timeout: 30_000,
    });

    const appOrigin = new URL(page.url()).origin;
    const keycloakAuth = page.waitForRequest((request) =>
      /\/realms\/[^/]+\/protocol\/openid-connect\/auth$/.test(
        new URL(request.url()).pathname,
      ),
    );
    const appPaths = recordAppNavigations(page, appOrigin);

    await loginWithKeycloakPassword(page, creds, "legacy");
    await completeLoginAndOnboard(page, creds.username);

    const authUrl = new URL((await keycloakAuth).url());
    expect(authUrl.searchParams.get("redirect_uri")).toBe(
      `${appOrigin}/oauth/keycloak/callback`,
    );
    expect(appPaths).toContain("/oauth/keycloak/callback");
  });
});

test.describe("OAuth V2 login @login @oauth-v2", () => {
  test.beforeEach(async ({ request }, testInfo) => {
    test.skip(runUser(testInfo) !== "new-user", "new-user role only");
    await skipUnlessFlow(request, "oauth-v2");
  });

  test("lists each login provider as a link to /oauth/{id}/login", async ({
    page,
  }) => {
    const response = await page.request.get("/oauth/idp-providers");
    expect(response.ok()).toBe(true);
    const providers = (await response.json()) as IdpProvider[];
    expect(providers.length).toBeGreaterThan(0);

    await page.goto("/");
    for (const provider of providers) {
      const option = page.getByTestId(`v2-idp-provider-${provider.id}`);
      await expect(option).toBeVisible({ timeout: 30_000 });
      await expect(option).toHaveText(provider.title);
      await expect(option).toHaveAttribute(
        "href",
        new RegExp(`^/oauth/${provider.id}/login(\\?|$)`),
      );
    }
    await expect(page.getByRole("button", { name: GITHUB_LOGIN })).toHaveCount(
      0,
    );
  });

  test("signs in through /oauth/{id}/login and /oauth/{id}/callback", async ({
    page,
    baseURL,
  }) => {
    const creds = newUserCredentials();
    // The server's clock, so runner clock skew cannot affect the comparison.
    const serverClock = await page.request.get("/oauth/idp-providers");
    const signInStartedAt = new Date(serverClock.headers().date ?? NaN);
    expect(signInStartedAt.getTime()).not.toBeNaN();
    await page.goto("/");
    const option = page.getByRole("link", { name: GITHUB_LOGIN });
    await expect(option).toBeVisible({ timeout: 30_000 });
    const href = (await option.getAttribute("href")) ?? "";
    const providerId = /^\/oauth\/([^/?]+)\/login/.exec(href)?.[1];
    expect(providerId, `GitHub login link href: "${href}"`).toBeDefined();

    const appPaths = recordAppNavigations(page, new URL(page.url()).origin);

    await loginWithKeycloakPassword(page, creds, "oauth-v2");
    await completeLoginAndOnboard(page, creds.username);

    expect(appPaths).toContain(`/oauth/${providerId}/login`);
    expect(appPaths).toContain(`/oauth/${providerId}/callback`);

    await test.step("the org usage report records the sign-in", async () => {
      const login = await lastRecordedLogin(page, baseURL || "");
      expect(login.first_login_at).toBeTruthy();
      expect(parseUtc(login.last_login_at).getTime()).toBeGreaterThanOrEqual(
        signInStartedAt.getTime(),
      );
      expect(parseUtc(login.first_login_at).getTime()).toBeLessThanOrEqual(
        parseUtc(login.last_login_at).getTime(),
      );
    });
  });
});
