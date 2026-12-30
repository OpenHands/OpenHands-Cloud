import { test, expect } from "@playwright/test";

import { fetchWebClientConfig } from "../utils/billing";
import {
  e2eRunId,
  newUserEmail,
  runUser,
  superAdminApiKey,
} from "../utils/config";
import { HomePage } from "../pages";
import { Cleanup } from "../utils/cleanup";
import {
  createOrg,
  deleteOrg,
  deleteOrphanedAccounts,
  e2eOrgName,
  e2eTimestamp,
  inviteToOrg,
  provisionUser,
  type OrgResponse,
  type ProvisionUserResponse,
} from "../utils/org-management";

/**
 * Org management specs.
 *
 * This suite exercises the organization-management REST surface directly
 * (outside the browser) using a super-admin API key, then verifies the UI
 * reflects the newly provisioned org. It runs **only for the "new-user" role**:
 * the returning-user role is skipped inside each test (via ``runUser``) so a
 * run without ``KEYCLOAK_NEW_USER_USERNAME`` is unaffected.
 *
 * Flow:
 *  1. ``POST /api/organizations`` (superadmin) — create an e2e test org and
 *     capture the returned ``org_id``.
 *  2. ``POST /api/organizations/provision-user`` (superadmin, ``X-Org-Id``)
 *     — provision the New User (by email) into the new org. Idempotent, so
 *     re-runs only ensure membership and return the existing API key.
 *  3. Open the user-context-menu and verify the ``org-selector`` dropdown lists
 *     exactly two options: the user's "Personal Workspace" and the newly
 *     created org.
 *  4. Invite the New User into a second org, open the invite link in the
 *     New User's browser, and verify the user joins that org (OHE-4213).
 *  5. Mint a sign-up link for a fresh e2e-only email, set a password with it,
 *     and verify the same link is refused when opened or submitted again
 *     (OHE-4464). Runs only where the integrated password IDP is enabled.
 *
 * The created org name is timestamped so repeated runs do not collide with the
 * server's unique-name constraint (``409 OrgNameExistsError``). The name is
 * shared across the tests via module scope; ``test.describe.serial`` keeps the
 * REST setup before the UI check within a single worker. ``afterAll`` deletes
 * the org, so the New User's org list does not grow across runs.
 *
 * The super-admin API key (``SUPER_ADMIN_API_KEY``) must be unbound so the
 * server resolves the target org per-request from the ``X-Org-Id`` header —
 * the superadmin is not a member of the org it creates.
 */
test.describe.serial("org management", () => {
  // Runs only for the "new-user" role; skipped for "returning". The active
  // role is read from Playwright project metadata inside each test (see
  // runUser), so the skip happens at run time rather than at describe time.
  let org: OrgResponse;
  let provisioned: ProvisionUserResponse;
  const cleanup = new Cleanup();

  test.afterAll(async () => {
    await cleanup.run();
  });

  test("create an org and provision the new user into it", async ({
    baseURL,
  }, testInfo) => {
    test.skip(runUser(testInfo) !== "new-user", "new-user role only");

    const apiKey = superAdminApiKey();
    const email = newUserEmail();

    // 1. Create the organization.
    org = await createOrg(baseURL || "", apiKey, {
      name: e2eOrgName("test org"),
      contact_name: "Testy Tester",
      contact_email: "e2e_test@openhands.org",
    });
    const created = org;
    cleanup.defer(`delete org ${created.id}`, () =>
      deleteOrg(baseURL || "", apiKey, created.id),
    );

    console.log(`Created org "${org.name}" (id=${org.id})`);
    expect(org.id).toBeTruthy();
    expect(org.name).toContain("e2e test org");
    expect(org.contact_name).toBe("Testy Tester");
    expect(org.contact_email).toBe("e2e_test@openhands.org");

    // 2. Provision the New User into the new org. The endpoint is idempotent:
    //    if the user already exists (e.g. from a prior GitHub login), this
    //    only ensures org membership and returns the existing API key.
    provisioned = await provisionUser(baseURL || "", apiKey, org.id, {
      email,
      role: "member",
    });

    console.log(
      `Provisioned "${provisioned.email}" into org ${org.id} ` +
        `(action=${provisioned.action}, created=${provisioned.created})`,
    );
    expect(provisioned.email).toBe(email);
    expect(provisioned.org_id).toBe(org.id);
    expect(provisioned.api_key).toBeTruthy();
  });

  test("user-context-menu org-selector lists the user's workspaces and new org", async ({
    page,
  }, testInfo) => {
    test.skip(runUser(testInfo) !== "new-user", "new-user role only");
    // Depends on the prior REST test having created the org. ``serial`` skips
    // this test if that one failed, but guard explicitly for clarity.
    test.skip(!org, "org must be created by the prior test");

    const homePage = new HomePage(page);
    await homePage.goto();
    await homePage.openUserMenu();

    // The mobile drawer renders a second, hidden org-selector.
    const orgSelector = homePage.settingsScreen
      .getByTestId("settings-navbar-desktop")
      .getByTestId("org-selector");
    await expect(orgSelector).toBeVisible({ timeout: 10_000 });

    const trigger = orgSelector.getByTestId("dropdown-trigger");
    await expect(trigger).toBeEnabled({ timeout: 10_000 });
    await trigger.click();

    // The menu is portaled to <body>; closed menus are display:none.
    const listbox = page.getByRole("listbox");
    await expect(listbox).toBeVisible({ timeout: 10_000 });
    const options = listbox.getByRole("option");

    // Mirrors useOrganizations: org-only installs hide personal workspaces once
    // the user has a team org. Retries add orgs, so derive the list, don't count.
    const config = await fetchWebClientConfig(page.request);
    const orgsResponse = await page.request.get("/api/organizations");
    expect(orgsResponse.ok()).toBe(true);
    const { items } = (await orgsResponse.json()) as {
      items: Array<{ name: string; is_personal?: boolean }>;
    };
    const hidePersonal =
      config.feature_flags?.hide_personal_workspaces === true &&
      items.some((o) => !o.is_personal);
    const expected = items
      .filter((o) => !(hidePersonal && o.is_personal))
      .map((o) => (o.is_personal ? "Personal Workspace" : o.name))
      .sort();
    expect(expected).toContain(org.name);

    await expect(options).toHaveCount(expected.length, { timeout: 10_000 });
    const optionTexts = await options.allTextContents();
    console.log(`org-selector options: ${JSON.stringify(optionTexts)}`);
    expect(optionTexts.map((t) => t.trim()).sort()).toEqual(expected);
  });

  test("a signed-in user who opens an invite link joins the org", async ({
    page,
    baseURL,
  }, testInfo) => {
    test.skip(runUser(testInfo) !== "new-user", "new-user role only");

    const apiKey = superAdminApiKey();
    const inviteOrg = await createOrg(baseURL || "", apiKey, {
      name: e2eOrgName("invite org"),
      contact_name: "Testy Tester",
      contact_email: "e2e_test@openhands.org",
    });
    cleanup.defer(`delete org ${inviteOrg.id}`, () =>
      deleteOrg(baseURL || "", apiKey, inviteOrg.id),
    );

    const inviteUrl = await inviteToOrg(
      baseURL || "",
      apiKey,
      inviteOrg.id,
      newUserEmail(),
    );

    const accepted = page.waitForResponse(
      (response) =>
        response.request().method() === "POST" &&
        new URL(response.url()).pathname ===
          "/api/organizations/members/invite/accept",
      { timeout: 60_000 },
    );
    await page.goto(inviteUrl);
    const acceptResponse = await accepted;
    expect(acceptResponse.status()).toBe(200);
    expect((await acceptResponse.json()).org_id).toBe(inviteOrg.id);

    const orgsResponse = await page.request.get("/api/organizations");
    expect(orgsResponse.ok()).toBe(true);
    const { items } = (await orgsResponse.json()) as {
      items: Array<{ id: string }>;
    };
    expect(items.map((o) => o.id)).toContain(inviteOrg.id);
  });

  test("a sign-up link that already set a password is refused when used again", async ({
    baseURL,
    playwright,
  }, testInfo) => {
    test.skip(runUser(testInfo) !== "new-user", "new-user role only");

    // Without a session: the first use signs in as the account it creates.
    const api = await playwright.request.newContext({
      baseURL,
      ignoreHTTPSErrors: true,
    });
    cleanup.defer("dispose sign-up link request context", () => api.dispose());

    const status = await api.get("/api/idp/status");
    expect(status.ok(), await status.text()).toBe(true);
    test.skip(
      (await status.json()).enabled !== true,
      "the integrated password IDP is disabled (GET /api/idp/status)",
    );

    const apiKey = superAdminApiKey();
    const email = `signup-link-${e2eRunId()}-${e2eTimestamp().toLowerCase()}@e2e.example.com`;
    const minted = await api.post("/api/idp/signup-links", {
      headers: { Authorization: `Bearer ${apiKey}` },
      data: { email, role: "member" },
    });
    expect(minted.status(), await minted.text()).toBe(201);
    cleanup.defer(`delete accounts for ${email}`, () =>
      deleteOrphanedAccounts(
        baseURL || "",
        apiKey,
        email,
        "",
        "006 sign-up link",
      ),
    );
    const link = new URL((await minted.json()).url as string);
    const token = link.searchParams.get("token") ?? "";
    expect(token).toBeTruthy();

    const firstForm = await api.get(link.pathname + link.search);
    expect(firstForm.status()).toBe(200);

    const password = `e2e-${e2eRunId()}-first-password`;
    const firstUse = await api.post(link.pathname, {
      form: { token, password, confirm_password: password },
      maxRedirects: 0,
    });
    expect(firstUse.status()).toBe(302);
    expect(firstUse.headers().location).not.toContain("error=");

    const secondForm = await api.get(link.pathname + link.search);
    expect(secondForm.status()).toBe(400);
    expect((await secondForm.json()).detail).toContain("already been used");

    const replayed = `e2e-${e2eRunId()}-second-password`;
    const secondUse = await api.post(link.pathname, {
      form: { token, password: replayed, confirm_password: replayed },
      maxRedirects: 0,
    });
    expect(secondUse.status()).toBe(302);
    expect(
      new URL(secondUse.headers().location).searchParams.get("error"),
    ).toBe("link_used");
  });
});
