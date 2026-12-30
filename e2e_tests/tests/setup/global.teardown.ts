import { test as teardown } from "@playwright/test";

import { e2eRunId, isEnvironment } from "../../utils/config";
import { sweepE2eOrgs, sweepE2eUsers } from "../../utils/org-management";

// Runs after every test project, also when tests fail. Anything it deletes is
// an org or a user a spec's own cleanup missed, so a non-zero count is worth a
// look.
teardown("delete e2e data this run left behind", async ({ baseURL }) => {
  const apiKey = process.env.SUPER_ADMIN_API_KEY;
  teardown.skip(!apiKey, "SUPER_ADMIN_API_KEY is not set");
  teardown.skip(isEnvironment("production"), "never sweeps production");

  const runId = e2eRunId();
  const logPrefix = `Global teardown (run ${runId})`;
  const thisRun = (item: { runId: string | null }) => item.runId === runId;
  await sweepE2eOrgs(baseURL || "", apiKey!, thisRun, logPrefix);
  // Users after orgs: the server refuses to delete an org's last owner.
  await sweepE2eUsers(baseURL || "", apiKey!, thisRun, logPrefix);
});
