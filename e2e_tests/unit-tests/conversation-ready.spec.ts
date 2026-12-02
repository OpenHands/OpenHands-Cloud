import { expect, test, type Page } from "@playwright/test";

import { ConversationPage } from "../pages/ConversationPage";

// A fast agent can finish before the page loads, so a finished conversation
// must count as ready.
const chatShell = (status: string) => `<!doctype html><html><body>
  <div data-testid="interactive-chat-box">chat</div>
  <div data-testid="chat-input">input</div>
  ${status}
</body></html>`;

async function showConversation(page: Page, status: string): Promise<void> {
  await page.setContent(chatShell(status));
}

for (const [state, testId] of [
  ["running", "conversation-status-working"],
  ["idle", "conversation-status-active"],
  ["finished", "conversation-status-check"],
]) {
  test(`a ${state} conversation is ready`, async ({ page }) => {
    await showConversation(
      page,
      `<span data-testid="${testId}" style="display:inline-block;width:6px;height:6px"></span>`,
    );

    await new ConversationPage(page).waitForConversationReady(5_000);
  });
}

test.describe("opening an existing conversation", () => {
  test.use({ baseURL: "http://app.test" });

  test("a finished conversation opens", async ({ page }) => {
    await page.route("http://app.test/conversation/abc", (route) =>
      route.fulfill({
        contentType: "text/html",
        body: chatShell(
          `<span data-testid="conversation-status-check" style="display:inline-block;width:6px;height:6px"></span>`,
        ),
      }),
    );

    await new ConversationPage(page).gotoConversation("abc");
  });
});

test("a conversation with no status is not ready", async ({ page }) => {
  await showConversation(page, "");

  await expect(
    new ConversationPage(page).waitForConversationReady(1_000),
  ).rejects.toThrow(/did not become ready within 1000ms/);
});
