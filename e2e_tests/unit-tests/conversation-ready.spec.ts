import { expect, test, type Page } from "@playwright/test";

import { ConversationPage } from "../pages/ConversationPage";

const dot = (testId: string) =>
  `<span data-testid="${testId}" style="display:inline-block;width:6px;height:6px"></span>`;

function chatShell(status: string, { box = true, input = true } = {}): string {
  return `<!doctype html><html><body>
  ${box ? '<div data-testid="interactive-chat-box">chat</div>' : ""}
  ${input ? '<div data-testid="chat-input">input</div>' : ""}
  ${status}
</body></html>`;
}

async function showConversation(
  page: Page,
  status: string,
  shell?: { box?: boolean; input?: boolean },
): Promise<void> {
  await page.setContent(chatShell(status, shell));
}

// A fast agent can finish before the page loads, so a finished conversation
// must count as ready.
for (const [signal, status] of [
  ["a running conversation", dot("conversation-status-working")],
  ["an idle conversation", dot("conversation-status-active")],
  ["a finished conversation", dot("conversation-status-check")],
  ["the chat status indicator", dot("chat-status-indicator")],
  ["the waiting-for-task text", "<p>Waiting for task</p>"],
]) {
  test(`${signal} is ready`, async ({ page }) => {
    await showConversation(page, status);

    await new ConversationPage(page).waitForConversationReady(5_000);
  });
}

test("several ready signals at once are ready", async ({ page }) => {
  await showConversation(
    page,
    dot("chat-status-indicator") + dot("conversation-status-check"),
  );

  await new ConversationPage(page).waitForConversationReady(5_000);
});

test("a conversation with no status is not ready", async ({ page }) => {
  await showConversation(page, "");

  await expect(
    new ConversationPage(page).waitForConversationReady(1_000),
  ).rejects.toThrow(/did not become ready within 1000ms/);
});

const withoutShellPart: Array<[string, { box?: boolean; input?: boolean }]> = [
  ["chat box", { box: false }],
  ["chat input", { input: false }],
];

for (const [missing, shell] of withoutShellPart) {
  test(`a ready signal without the ${missing} is not ready`, async ({
    page,
  }) => {
    await showConversation(page, dot("conversation-status-check"), shell);

    await expect(
      new ConversationPage(page).waitForConversationReady(1_000),
    ).rejects.toThrow();
  });
}

test("an error banner fails the wait with its message", async ({ page }) => {
  await showConversation(
    page,
    '<div data-testid="error-message-banner">sandbox failed</div>',
  );

  await expect(
    new ConversationPage(page).waitForConversationReady(5_000),
  ).rejects.toThrow(/failed to become ready: .*sandbox failed/);
});

test.describe("opening an existing conversation", () => {
  test.use({ baseURL: "http://app.test" });

  test("a finished conversation opens", async ({ page }) => {
    await page.route("http://app.test/conversation/abc", (route) =>
      route.fulfill({
        contentType: "text/html",
        body: chatShell(dot("conversation-status-check")),
      }),
    );

    await new ConversationPage(page).gotoConversation("abc");
  });

  test("it waits for the ready signal", async ({ page }) => {
    const signal = JSON.stringify(dot("conversation-status-check"));
    const body = `${chatShell("")}<script>setTimeout(() => document.body.insertAdjacentHTML("beforeend", ${signal}), 1500)</script>`;
    await page.route("http://app.test/conversation/abc", (route) =>
      route.fulfill({ contentType: "text/html", body }),
    );

    await new ConversationPage(page).gotoConversation("abc");

    expect(await page.getByTestId("conversation-status-check").count()).toBe(1);
  });
});

test.describe("waiting for an agent message", () => {
  const startupError =
    '<div data-testid="conversation-startup-progress"><span role="status">Error</span>' +
    '<p role="alert">The system is at capacity right now.</p></div>';

  test("a matching message is returned", async ({ page }) => {
    await showConversation(
      page,
      '<div data-testid="agent-message">digest abc123</div>',
    );

    expect(
      await new ConversationPage(page).waitForMessageContaining(
        "abc123",
        5_000,
      ),
    ).toContain("abc123");
  });

  test("a failed conversation start fails the wait at once with its error", async ({
    page,
  }) => {
    await showConversation(page, startupError);
    const started = Date.now();

    await expect(
      new ConversationPage(page).waitForMessageContaining("abc123", 30_000),
    ).rejects.toThrow(/failed to start .*: The system is at capacity/);
    expect(Date.now() - started).toBeLessThan(10_000);
  });

  test("a failed start that shows up later still fails the wait", async ({
    page,
  }) => {
    await showConversation(page, "");
    await page.evaluate(
      (html) =>
        setTimeout(
          () => document.body.insertAdjacentHTML("beforeend", html),
          6_000,
        ),
      startupError,
    );

    await expect(
      new ConversationPage(page).waitForMessageContaining("abc123", 30_000),
    ).rejects.toThrow(/failed to start/);
  });
});
