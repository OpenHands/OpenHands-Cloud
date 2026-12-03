import { expect, test } from "@playwright/test";
import { createServer, type Server } from "http";
import type { AddressInfo } from "net";

import { orgApiKeyName, provisionUser } from "../utils/org-management";

test.describe("provisionUser against a stand-in provision endpoint", () => {
  let server: Server;
  let baseUrl = "";
  let requests: Array<{ orgId?: string; body: Record<string, unknown> }> = [];

  test.beforeAll(async () => {
    server = createServer((req, res) => {
      let raw = "";
      req.on("data", (chunk) => {
        raw += chunk;
      });
      req.on("end", () => {
        requests.push({
          orgId: req.headers["x-org-id"] as string | undefined,
          body: JSON.parse(raw),
        });
        res.writeHead(200, { "Content-Type": "application/json" });
        res.end(JSON.stringify({ api_key: "k", user_id: "u" }));
      });
    });
    await new Promise<void>((resolve) => server.listen(0, resolve));
    baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}/`;
  });

  test.afterAll(async () => {
    await new Promise((resolve) => server.close(resolve));
  });

  test.beforeEach(() => {
    requests = [];
  });

  // A name shared across orgs would hand a later org the key of an earlier one.
  test("asks for a key named for the target org", async () => {
    await provisionUser(baseUrl, "admin", "org-a", { email: "a@e2e" });
    await provisionUser(baseUrl, "admin", "org-b", { email: "a@e2e" });

    const [first, second] = requests.map(({ body }) => body.api_key_name);
    expect(first).toBe(orgApiKeyName("org-a"));
    expect(second).toBe(orgApiKeyName("org-b"));
    expect(first).not.toBe(second);
  });

  test("sends the target org and the rest of the payload unchanged", async () => {
    await provisionUser(baseUrl, "admin", "org-a", {
      email: "a@e2e",
      role: "owner",
    });

    expect(requests[0].orgId).toBe("org-a");
    expect(requests[0].body).toMatchObject({ email: "a@e2e", role: "owner" });
  });

  test("a key name left undefined gets the org's name", async () => {
    await provisionUser(baseUrl, "admin", "org-a", {
      email: "a@e2e",
      api_key_name: undefined,
    });

    expect(requests[0].body.api_key_name).toBe(orgApiKeyName("org-a"));
  });

  test("a key name the caller sets is kept", async () => {
    await provisionUser(baseUrl, "admin", "org-a", {
      email: "a@e2e",
      api_key_name: "managed-key-e2e-owner-1",
    });

    expect(requests[0].body.api_key_name).toBe("managed-key-e2e-owner-1");
  });
});
