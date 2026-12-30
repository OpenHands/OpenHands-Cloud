import {
  test,
  expect,
  type APIResponse,
  type Locator,
  type Page,
} from "@playwright/test";

import { fetchWebClientConfig } from "../utils/billing";
import { Cleanup } from "../utils/cleanup";
import { runUser, superAdminApiKey } from "../utils/config";
import {
  e2eOrgName,
  e2eTimestamp,
  e2eUserEmail,
} from "../utils/org-management";

/**
 * Super Admin dashboard.
 *
 * Drives the dashboard as an instance Super Admin, from its entry in the
 * Settings account menu through the instance-level actions, on a throwaway
 * user and two throwaway organizations:
 *  - create an organization with the throwaway user as its owner;
 *  - grant and revoke Super Admin;
 *  - change a membership role, remove the membership and add it back;
 *  - suspend and re-activate the account;
 *  - delete the organization, then the user.
 *
 * The throwaway user and the organization it starts in are created over REST
 * with the signed-in session. It runs under whichever role is a Super Admin and
 * skips when the dashboard is disabled (`feature_flags.enable_super_admin`) or
 * when user provisioning is off. The Returning User is a long-lived account
 * that is not an instance's first Super Admin, so when it lacks the role and
 * `SUPER_ADMIN_API_KEY` is set, the spec grants it Super Admin through that
 * key for the run and revokes exactly that grant afterwards. Without the key,
 * a signed-in user who is not a Super Admin skips. Everything it creates is
 * deleted afterwards, also when a step fails.
 *
 * The test suspends and deletes its user, so it cannot share the member
 * fixture user and creates its own. That user's email (`e2eUserEmail`) and
 * the organization names (`e2eOrgName`) carry the run ID, so the global setup
 * and teardown delete what a crashed run leaves behind.
 */

interface Organization {
  id: string;
}

interface ProvisionedUser {
  user_id: string;
}

interface CurrentUser {
  id: string;
}

interface AdminUsers {
  items: {
    user_id: string;
    memberships: { org_id: string; role: string }[];
  }[];
}

const CONTACT_NAME = "Super Admin E2E";
const CONTACT_EMAIL = "sa-e2e@example.com";

// The user this run granted Super Admin to, so afterEach revokes only that.
let grantedSuperAdminUserId: string | undefined;

async function json<T>(response: APIResponse, operation: string): Promise<T> {
  if (!response.ok()) {
    throw new Error(
      `${operation} failed (${response.status()} ${response.statusText()}): ${await response.text()}`,
    );
  }
  return (await response.json()) as T;
}

/**
 * Call a Super Admin endpoint with `SUPER_ADMIN_API_KEY` instead of the
 * browser session (the `request` fixture carries the session cookie too).
 */
async function superAdminCall(
  baseUrl: string,
  method: "POST" | "DELETE",
  path: string,
  body?: Record<string, unknown>,
): Promise<void> {
  const response = await fetch(new URL(path, baseUrl), {
    method,
    headers: {
      Authorization: `Bearer ${superAdminApiKey()}`,
      "Content-Type": "application/json",
    },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!response.ok) {
    throw new Error(
      `${method} ${path} failed (${response.status} ${response.statusText}): ${await response.text()}`,
    );
  }
}

/**
 * Delete through the signed-in Super Admin session. A 404 counts as deleted:
 * the test's last step deletes organization B and the user itself.
 */
async function deleteAsSuperAdmin(page: Page, path: string): Promise<void> {
  const response = await page.request.delete(path);
  if (!response.ok() && response.status() !== 404) {
    throw new Error(
      `DELETE ${path} failed (${response.status()} ${response.statusText()}): ${await response.text()}`,
    );
  }
}

/** Open a dashboard page from the desktop sidebar and wait for it. */
async function openDashboardPage(
  page: Page,
  path: string,
  pageTestId: string,
): Promise<void> {
  await page
    .getByTestId("super-admin-navbar")
    .getByTestId(`sidebar-settings-${path}`)
    .click();
  await expect(page.getByTestId(pageTestId)).toBeVisible();
}

/** Open the Manage user modal for one user from the Users page. */
async function openManageUser(
  page: Page,
  email: string,
  userId: string,
): Promise<Locator> {
  await openDashboardPage(page, "/super-admin/users", "super-admin-users");
  await page.getByTestId("super-admin-user-search").fill(email);
  await page.getByTestId(`super-admin-user-actions-${userId}`).click();
  await page.getByTestId(`super-admin-manage-user-${userId}`).click();
  const modal = page.getByTestId("super-admin-groups-modal");
  await expect(modal).toBeVisible();
  return modal;
}

// The Manage user modal slides between its panels; reduced motion turns that off.
test.use({ contextOptions: { reducedMotion: "reduce" } });

test.describe("Super Admin dashboard @super-admin", () => {
  const cleanup = new Cleanup();

  test.beforeEach(async ({ baseURL, page }, testInfo) => {
    const config = await fetchWebClientConfig(page.request);
    test.skip(
      !config.feature_flags?.enable_super_admin,
      "the Super Admin dashboard is disabled (feature_flags.enable_super_admin is falsy)",
    );
    test.skip(
      config.user_provisioning_enabled !== true,
      "user provisioning is disabled (user_provisioning_enabled is falsy)",
    );

    let response = await page.request.get("/api/admin/users");
    if (
      !response.ok() &&
      runUser(testInfo) === "returning" &&
      process.env.SUPER_ADMIN_API_KEY
    ) {
      const me = await json<CurrentUser>(
        await page.request.get("/api/v1/users/me"),
        "load current user",
      );
      await superAdminCall(baseURL || "", "POST", "api/admin/super-admins", {
        user_id: me.id,
      });
      grantedSuperAdminUserId = me.id;
      response = await page.request.get("/api/admin/users");
    }
    test.skip(
      !response.ok(),
      `the signed-in user is not a Super Admin (GET /api/admin/users returned ${response.status()})`,
    );
  });

  test.afterEach(async ({ baseURL }) => {
    // Newest-first: organization B, then the user, then organization A. The
    // server refuses to delete a user who is the last owner of an
    // organization, and the user only ever owns B.
    await cleanup.run();
    // Last: the deletions above need the session to still be a Super Admin.
    if (grantedSuperAdminUserId) {
      await superAdminCall(
        baseURL || "",
        "DELETE",
        `api/admin/super-admins/${grantedSuperAdminUserId}`,
      );
      grantedSuperAdminUserId = undefined;
    }
  });

  test("manages organizations, Super Admins and users", async ({ page }) => {
    test.setTimeout(6 * 60_000);

    const timestamp = e2eTimestamp();
    const email = e2eUserEmail("sa", timestamp);
    const orgBName = e2eOrgName("super admin b", timestamp);

    // For the instance's first Super Admin, the setup guide's floating panel
    // starts open and can cover row actions. Collapse it whenever it shows.
    await page.addLocatorHandler(
      page.getByTestId("super-admin-setup-floating-panel"),
      async () => {
        await page.getByTestId("super-admin-setup-floating-toggle").click();
      },
    );

    const { orgAId, userId } =
      await test.step("arrange an organization and a member over REST", async () => {
        const orgA = await json<Organization>(
          await page.request.post("/api/organizations", {
            data: {
              name: e2eOrgName("super admin a", timestamp),
              contact_name: CONTACT_NAME,
              contact_email: CONTACT_EMAIL,
            },
          }),
          "create organization A",
        );
        cleanup.defer(`delete organization A ${orgA.id}`, () =>
          deleteAsSuperAdmin(page, `/api/admin/organizations/${orgA.id}`),
        );

        const user = await json<ProvisionedUser>(
          await page.request.post("/api/organizations/provision-user", {
            headers: { "X-Org-Id": orgA.id },
            data: { email, role: "member" },
          }),
          "provision the test user",
        );
        cleanup.defer(`delete user ${user.user_id}`, () =>
          deleteAsSuperAdmin(page, `/api/admin/users/${user.user_id}`),
        );
        return { orgAId: orgA.id, userId: user.user_id };
      });

    await test.step("open the dashboard from Settings", async () => {
      await page.goto("/settings");
      await page
        .getByTestId("settings-navbar-desktop")
        .getByTestId("settings-nav-user-trigger")
        .click();
      await page.getByTestId("settings-nav-super-admin").click();
      await expect(page).toHaveURL(/\/super-admin$/);
      await expect(page.getByTestId("super-admin-dashboard")).toBeVisible();
    });

    const orgBId =
      await test.step("create an organization owned by the test user", async () => {
        await openDashboardPage(
          page,
          "/super-admin/organizations",
          "super-admin-organizations",
        );
        await page.getByTestId("super-admin-create-org").click();
        const form = page.getByTestId("create-organization-form");
        await form.getByTestId("create-organization-name").fill(orgBName);

        const owner = form.getByTestId("create-organization-owner");
        await owner.getByTestId("dropdown-trigger").click();
        await owner.getByRole("combobox").fill(email);
        await page.getByRole("option", { name: email, exact: true }).click();

        await form
          .getByTestId("create-organization-contact-name")
          .fill(CONTACT_NAME);
        await form
          .getByTestId("create-organization-contact-email")
          .fill(CONTACT_EMAIL);

        const created = page.waitForResponse(
          (response) =>
            response.request().method() === "POST" &&
            new URL(response.url()).pathname === "/api/organizations",
        );
        // The page header has a button with the same name.
        await form.getByRole("button", { name: "Create organization" }).click();
        const response = await created;
        expect(response.ok(), "create organization B").toBe(true);
        const orgB = (await response.json()) as Organization;
        cleanup.defer(`delete organization B ${orgB.id}`, () =>
          deleteAsSuperAdmin(page, `/api/admin/organizations/${orgB.id}`),
        );
        await expect(form).toBeHidden();

        const { items: users } = await json<AdminUsers>(
          await page.request.get(
            `/api/admin/directory/users?q=${encodeURIComponent(email)}`,
          ),
          "load users",
        );
        const membership = users
          .find((user) => user.user_id === userId)
          ?.memberships.find((item) => item.org_id === orgB.id);
        expect(membership?.role).toBe("owner");
        return orgB.id;
      });

    await test.step("grant and revoke Super Admin", async () => {
      await openDashboardPage(page, "/super-admin/users", "super-admin-users");
      await page.getByTestId("super-admin-user-search").fill(email);
      await page.getByTestId(`super-admin-user-actions-${userId}`).click();
      await page.getByTestId(`super-admin-user-grant-admin-${userId}`).click();
      const granted = page.waitForResponse(
        (response) =>
          response.request().method() === "POST" &&
          new URL(response.url()).pathname === "/api/admin/super-admins",
      );
      await page
        .getByTestId("super-admin-user-grant-admin-confirm-submit")
        .click();
      expect((await granted).ok(), "grant Super Admin").toBe(true);

      await openDashboardPage(
        page,
        "/super-admin/admins",
        "super-admin-admins",
      );
      const actions = page.getByTestId(`super-admin-admin-actions-${userId}`);
      await actions.click();
      await page.getByTestId(`super-admin-admin-revoke-${userId}`).click();
      await page.getByTestId("super-admin-revoke-confirm-submit").click();
      await expect(actions).toHaveCount(0);
    });

    await test.step("change, remove and re-add a membership", async () => {
      const modal = await openManageUser(page, email, userId);
      const roleInOrgA = modal.getByTestId(
        `super-admin-group-current-role-${orgAId}`,
      );

      // The role dropdown is re-mounted when the reloaded user list carries the
      // new role, which closes any menu opened before that reload lands.
      let roleSaved = false;
      const saved = page.waitForResponse((response) => {
        roleSaved ||=
          new URL(response.url()).pathname ===
          `/api/admin/directory/users/${userId}/groups`;
        return roleSaved;
      });
      const reloaded = page.waitForResponse(
        (response) =>
          roleSaved &&
          response.request().method() === "GET" &&
          new URL(response.url()).pathname === "/api/admin/directory/users",
      );
      await roleInOrgA.getByTestId("dropdown-trigger").click();
      await page.getByRole("option", { name: "Admin", exact: true }).click();
      expect((await saved).ok(), "change the role in organization A").toBe(
        true,
      );
      await reloaded;
      await expect(roleInOrgA.getByRole("combobox")).toHaveValue("Admin");

      await roleInOrgA.getByTestId("dropdown-trigger").click();
      await page
        .getByTestId(`super-admin-group-current-role-${orgAId}-remove`)
        .click();
      await modal.getByTestId("super-admin-groups-remove-confirm").click();
      await expect(roleInOrgA).toHaveCount(0);

      await modal.getByTestId("super-admin-groups-add").click();
      const addToOrgA = modal.getByTestId(`super-admin-group-add-${orgAId}`);
      await addToOrgA.click();
      await page
        .getByTestId(`super-admin-group-add-role-${orgAId}-member`)
        .click();
      await expect(addToOrgA).toHaveCount(0);
      await modal.getByTestId("super-admin-groups-footer-done").click();
      await expect(roleInOrgA.getByRole("combobox")).toHaveValue("Member");
    });

    await test.step("suspend and re-activate the account", async () => {
      const modal = page.getByTestId("super-admin-groups-modal");
      await modal.getByTestId("super-admin-user-suspend").click();
      await modal.getByTestId("super-admin-user-activate").click();
      await expect(modal.getByTestId("super-admin-user-suspend")).toBeVisible();
      await modal.getByTestId("super-admin-groups-footer-close").click();
      await expect(modal).toBeHidden();
    });

    await test.step("delete the organization, then the user", async () => {
      await openDashboardPage(
        page,
        "/super-admin/organizations",
        "super-admin-organizations",
      );
      await page.getByTestId("super-admin-org-search").fill(orgBName);
      const orgActions = page.getByTestId(`super-admin-org-actions-${orgBId}`);
      await orgActions.click();
      await page.getByTestId(`super-admin-org-remove-${orgBId}`).click();
      await page.getByTestId("super-admin-org-confirm-submit").click();
      await expect(orgActions).toHaveCount(0);

      const modal = await openManageUser(page, email, userId);
      await modal.getByTestId("super-admin-user-delete").click();
      await modal.getByTestId("super-admin-user-delete-confirm").click();
      await expect(modal).toBeHidden();
      await expect(
        page.getByTestId(`super-admin-user-actions-${userId}`),
      ).toHaveCount(0);
    });
  });
});
