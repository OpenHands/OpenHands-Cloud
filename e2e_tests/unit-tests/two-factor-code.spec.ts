import { expect, test, type Page } from "@playwright/test";

import { handle2FA } from "../utils/auth-helpers";

/**
 * Unit tests for handle2FA.
 *
 * GitHub's own script usually auto-submits the code. Clicking Verify on a form
 * it already submitted resends the spent code and GitHub rejects it. These
 * tests drive the real helper against route-intercepted fixtures of the page.
 */

const TWO_FACTOR_URL = "https://github.com/sessions/two-factor/app";
const NEXT_URL = "https://github.com/login/oauth/authorize?client_id=test";
const TEST_SECRET = "JBSWY3DPEHPK3PXP";

const nextHtml = "<!doctype html><html><body><h1>Authorize</h1></body></html>";

/**
 * Fixture of the code entry page. `onInput` runs when the code field changes
 * and `onVerify` when Verify is clicked; both are inline script bodies.
 */
function twoFactorHtml(onInput: string, onVerify: string): string {
  return `<!doctype html><html><body>
  <div id="error" hidden>The two-factor code you entered has already been used or is too old to be used.</div>
  <input name="app_otp" />
  <button type="button" id="verify">Verify</button>
  <script>
    window.inputs = 0;
    const next = () => window.location.replace("${NEXT_URL}");
    const showError = () => { document.getElementById("error").hidden = false; };
    document.querySelector("input").addEventListener("input", () => {
      window.inputs += 1;
      ${onInput}
    });
    document.getElementById("verify").addEventListener("click", () => {
      fetch("https://github.com/__verify");
      ${onVerify}
    });
  </script>
</body></html>`;
}

async function routeTwoFactor(page: Page, html: string): Promise<void> {
  await page.route("https://github.com/sessions/two-factor/**", (route) =>
    route.fulfill({ status: 200, contentType: "text/html", body: html }),
  );
  await page.route("https://github.com/login/oauth/authorize**", (route) =>
    route.fulfill({ status: 200, contentType: "text/html", body: nextHtml }),
  );
}

test("does not click Verify when auto-submit lands after the old 3s limit", async ({
  page,
}) => {
  test.setTimeout(60_000);
  let verifyClicks = 0;
  await page.route("https://github.com/__verify", (route) => {
    verifyClicks += 1;
    return route.fulfill({ status: 204 });
  });
  await routeTwoFactor(page, twoFactorHtml("setTimeout(next, 5000);", ""));
  await page.goto(TWO_FACTOR_URL);

  await handle2FA(page, TEST_SECRET);

  expect(page.url()).toBe(NEXT_URL);
  expect(verifyClicks).toBe(0);
});

test("clicks Verify when the page never auto-submits", async ({ page }) => {
  test.setTimeout(60_000);
  await routeTwoFactor(page, twoFactorHtml("", "next();"));
  await page.goto(TWO_FACTOR_URL);

  await handle2FA(page, TEST_SECRET);

  expect(page.url()).toBe(NEXT_URL);
});

test("retries with a new code when GitHub reports the code as used", async ({
  page,
}) => {
  test.setTimeout(120_000);
  await routeTwoFactor(
    page,
    twoFactorHtml(
      "if (window.inputs === 1) { showError(); } else { setTimeout(next, 500); }",
      "",
    ),
  );
  await page.goto(TWO_FACTOR_URL);

  await handle2FA(page, TEST_SECRET);

  expect(page.url()).toBe(NEXT_URL);
});
