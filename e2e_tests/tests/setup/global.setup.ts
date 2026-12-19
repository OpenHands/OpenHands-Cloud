import { test as setup } from "@playwright/test";

import { e2eRunId, isEnvironment } from "../../utils/config";
import { sweepE2eOrgs, sweepE2eUsers } from "../../utils/org-management";

// Older than any run still in progress, so concurrent runs keep their data.
const STALE_AFTER_MS = 2 * 60 * 60 * 1000;

// Catches what crashed runs left behind, before this run's specs create more.
setup("delete e2e data earlier runs left behind", async ({ baseURL }) => {
  const apiKey = process.env.SUPER_ADMIN_API_KEY;
  setup.skip(!apiKey, "SUPER_ADMIN_API_KEY is not set");
  setup.skip(isEnvironment("production"), "never sweeps production");

  const runId = e2eRunId();
  const cutoff = Date.now() - STALE_AFTER_MS;
  const stale = (item: { runId: string | null; createdAt: Date }) =>
    item.runId !== runId && item.createdAt.getTime() < cutoff;
  await sweepE2eOrgs(baseURL || "", apiKey!, stale, "Global setup");
  // Users after orgs: the server refuses to delete an org's last owner.
  await sweepE2eUsers(baseURL || "", apiKey!, stale, "Global setup");
});
