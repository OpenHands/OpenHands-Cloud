import { test, expect } from "@playwright/test";
import { HomePage } from "../pages";
import { runUser } from "../utils/config";
import { githubLoginOption } from "../utils/auth-helpers";

/**
 * Logout specs.
 *
 * Ported from saas_deploy's `e2e_tests/tests/smoke.spec.ts` (the logout +
 * return-to-login flow). This spec destroys the authenticated session, so it
 * must run after every other spec in the project. It intentionally keeps a
 * letter-prefixed filename (`logout.spec.ts`, no number) rather than a numeric
 * prefix like the others: ASCII digits sort before letters, so any numbered
 * spec will always precede it — keeping logout last without ever needing to
 * renumber it as new specs are added.
 *
 * As with the rest of the harness, each spec runs once per user role
 * (returning / new-user); the active role is read from project metadata via
 * `runUser(testInfo)`.
 */

test.describe("logout @logout", () => {
  test("should be able to logout and return to login screen", async ({
    page,
    context,
  }, testInfo) => {
    const homePage = new HomePage(page);
    test.info().annotations.push({
      type: "user",
      description: runUser(testInfo),
    });

    await homePage.goto();
    const logoutResponse = page.waitForResponse(
      (response) =>
        response.request().method() === "POST" &&
        new URL(response.url()).pathname === "/api/logout",
    );
    await homePage.logout();

    // The server must clear the session itself, not leave it to the client.
    const logout = await logoutResponse;
    expect(logout.ok(), `POST /api/logout returned ${logout.status()}`).toBe(
      true,
    );

    // Verify the login screen is visible — the GitHub login option renders
    // once the redirect back from Keycloak completes.
    const loginSection = githubLoginOption(page);
    await expect(loginSection).toBeVisible({ timeout: 10_000 });

    // Verify the keycloak_auth cookie is cleared on logout.
    const cookiesAfter = await context.cookies();
    const keycloakCookieAfter = cookiesAfter.find(
      (c) => c.name === "keycloak_auth",
    );
    console.log(
      `keycloak_auth cookie after logout: ${keycloakCookieAfter ? "present" : "not present"}`,
    );
    expect(keycloakCookieAfter).toBeUndefined();

    await page.screenshot({
      path: "test-results/screenshots/logout-login-screen.png",
    });

    // Opening the app again must not restore the session (OHE-4324): the
    // identity provider may still hold its own session after logout.
    await page.goto("/");
    await page.waitForURL(/\/login/, { timeout: 30_000 });
    await expect(githubLoginOption(page)).toBeVisible({ timeout: 30_000 });
    await expect(page.getByTestId("home-screen")).toBeHidden();
    const me = await page.request.get("/api/v1/users/me");
    expect(me.status(), "GET /api/v1/users/me after reopening the app").toBe(
      401,
    );

    console.log(
      "Logout test passed: session cleared, login screen shown, and reopening the app stays signed out",
    );
  });
});
