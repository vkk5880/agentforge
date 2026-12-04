import { expect, test, type Page } from "@playwright/test";

import { API_URL, seedIds } from "../support/env";
import {
  describeTest,
  gotoView,
  MASTER,
  openApp,
  pause,
  selectMission,
  WORKER,
} from "../support/helpers";

async function openHub(page: Page): Promise<void> {
  await openApp(page);
  await selectMission(page, seedIds().demo);
  await gotoView(page, "Knowledge Hub");
  await expect(page.getByRole("tablist", { name: "Hub zones" })).toBeVisible();
}

const ZONES: { tab: RegExp; expected: string }[] = [
  { tab: /1\. Mission Charter/, expected: "Deliver" },
  { tab: /2\. Research Library/, expected: "Auth research overview: Argon2id for password hashing." },
  { tab: /3\. Summary Notes/, expected: "Verified payments summary: provider-hosted checkout" },
  { tab: /4\. Shared Watchlist/, expected: "Provider rate limits apply to refund calls." },
  {
    tab: /5\. Cross-Agent Research Requests/,
    expected: "Checkout needs the refund reconciliation window.",
  },
  { tab: /6\. Mission & Agent Logs/, expected: "Charter approved and research package finalized." },
  { tab: /7\. Access Control & Decisions/, expected: "Raw payments research is out of branch" },
];

test.describe("knowledge hub", () => {
  test("the hub exposes seven zones as tabs and the first one is selected", async ({ page }) => {
    describeTest("Seven numbered zone tabs render, with Mission Charter selected and ACL read allowed.");
    await openHub(page);
    await expect(page.getByRole("tab")).toHaveCount(7);
    await expect(page.getByRole("tab", { name: /1\. Mission Charter/ })).toHaveAttribute(
      "aria-selected",
      "true",
    );
    await expect(page.getByTestId("acl-badge")).toHaveText("ACL: read allowed");
  });

  test("each zone lists the entries written by real agents", async ({ page }) => {
    describeTest("Walk all seven zones and see the charter, research, summary note, watchlist warning, request, log and permission decisions.");
    await openHub(page);
    for (const zone of ZONES) {
      await page.getByRole("tab", { name: zone.tab }).click();
      await expect(page.getByRole("tab", { name: zone.tab })).toHaveAttribute(
        "aria-selected",
        "true",
      );
      await expect(page.getByTestId("acl-badge")).toHaveText("ACL: read allowed");
      await expect(page.getByRole("main")).toContainText(zone.expected);
      await pause(page, 700);
    }
  });

  test("the research library shows version badges and the decisions zone shows outcome badges", async ({
    page,
  }) => {
    describeTest("Research Library entries carry a version status (v1); Decisions entries carry APPROVE, DENY and ALTERNATIVE.");
    await openHub(page);
    await page.getByRole("tab", { name: /2\. Research Library/ }).click();
    const entry = page.locator('[data-testid^="entry-"]', {
      hasText: "Auth research overview",
    });
    await expect(entry).toHaveCount(1);
    await expect(entry.locator('[data-testid^="status-"]')).toHaveText("v1");
    await expect(entry).toContainText("by sub-auth");
    await page.getByRole("tab", { name: /7\. Access Control & Decisions/ }).click();
    const statuses = page.locator('[data-testid^="status-"]');
    await expect(statuses).toHaveCount(4);
    await expect(statuses.filter({ hasText: "DENY" })).toHaveCount(2);
    await expect(statuses.filter({ hasText: "APPROVE" })).toHaveCount(1);
    await expect(statuses.filter({ hasText: "ALTERNATIVE" })).toHaveCount(1);
    await pause(page, 800);
  });

  test("the branch filter narrows the research library to one branch", async ({ page }) => {
    describeTest("Typing research/payments into the branch filter hides the auth entries.");
    await openHub(page);
    await page.getByRole("tab", { name: /2\. Research Library/ }).click();
    await expect(page.getByRole("main")).toContainText("Auth research overview");
    await page.getByLabel("Branch path filter").fill("research/payments");
    await expect(page.getByRole("main")).toContainText("raw payments schema");
    await expect(page.getByRole("main")).not.toContainText("Auth research overview");
    await pause(page, 800);
  });

  test("a malformed or traversing branch filter is denied and the ACL badge stops saying allowed", async ({
    page,
  }) => {
    describeTest("A path with .. segments is rejected by the backend ACL and the page shows the error instead of data.");
    await openHub(page);
    await page.getByRole("tab", { name: /2\. Research Library/ }).click();
    await expect(page.getByTestId("acl-badge")).toHaveText("ACL: read allowed");
    await page.getByLabel("Branch path filter").fill("../escape");
    await expect(page.getByRole("alert")).toContainText("traversal");
    await expect(page.getByTestId("acl-badge")).not.toHaveText("ACL: read allowed");
    await pause(page, 1000);
  });

  test("backend ACL: a worker is denied other branches while the Master reads everything", async ({
    request,
  }) => {
    describeTest("Same read, two identities: the research worker gets 403 for payments raw data, the Master gets 200.");
    const url = `${API_URL}/api/v1/hub/${seedIds().demo}/artifacts`;
    const params = { zone: "RESEARCH_LIBRARY", branch_path: "research/payments/schema.md" };
    const denied = await request.get(url, { params, headers: WORKER });
    expect(denied.status()).toBe(403);
    expect(((await denied.json()) as { detail: string }).detail).toContain("may not READ");
    const allowed = await request.get(url, { params, headers: MASTER });
    expect(allowed.status()).toBe(200);
    expect(((await allowed.json()) as { content: string }).content).toBe("raw payments schema");
  });

  test("backend ACL: writes outside the assigned branch are refused", async ({ request }) => {
    describeTest("A sub-master may write inside its own branch but not into another branch of the library.");
    const url = `${API_URL}/api/v1/hub/${seedIds().demo}/artifacts`;
    const own = await request.post(url, {
      params: { zone: "RESEARCH_LIBRARY", branch_path: "research/auth/e2e-note" },
      headers: { ...WORKER, "X-Agent-Role": "SUBMASTER", "X-Assigned-Branch": "research/auth" },
      data: { content: "note inside the assigned branch", title: "e2e note" },
    });
    expect(own.status()).toBe(201);
    const other = await request.post(url, {
      params: { zone: "RESEARCH_LIBRARY", branch_path: "research/payments/e2e-note" },
      headers: { ...WORKER, "X-Agent-Role": "SUBMASTER", "X-Assigned-Branch": "research/auth" },
      data: { content: "note outside the assigned branch" },
    });
    expect(other.status()).toBe(403);
  });
});
