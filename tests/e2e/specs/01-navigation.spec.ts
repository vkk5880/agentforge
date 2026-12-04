import { expect, test } from "@playwright/test";

import { seedIds } from "../support/env";
import {
  describeTest,
  gotoView,
  openApp,
  pause,
  selectMission,
  VIEWS,
  type View,
} from "../support/helpers";

const HEADINGS: Record<View, string> = {
  "Mission Control": "Secure e-commerce checkout with refunds",
  "Agent Workforce": "Agent Workforce",
  "Task Explorer": "Task Explorer",
  "Knowledge Hub": "Knowledge Hub",
  "Issues & Permissions": "Issues & Permissions",
  "Verification & Replay": "Verification & Replay",
  "Guardian & Logs": "Guardian & Logs",
  "Agent Network": "Agent Network",
};

test.describe("navigation", () => {
  test("shell shows the product title, offline badge and a mission intake form before any mission is selected", async ({
    page,
  }) => {
    describeTest(
      "Open the app with no mission selected: title, offline connection badge, intake form and the eight sidebar sections.",
    );
    await openApp(page);
    await expect(page.getByTestId("connection-badge")).toHaveAttribute("data-state", "offline");
    await expect(page.getByTestId("connection-badge")).toHaveText("Live: offline");
    await expect(page.getByRole("heading", { name: "Start a mission" })).toBeVisible();
    await expect(page.getByLabel("Mission objective")).toBeVisible();
    const nav = page.getByRole("navigation", { name: "Mission Control sections" });
    for (const view of VIEWS) {
      await expect(nav.getByRole("button", { name: view, exact: true })).toBeVisible();
    }
    await pause(page, 800);
  });

  test("views other than Mission Control ask for a mission when none is selected", async ({
    page,
  }) => {
    describeTest("Without an active mission every data view tells the user to select or start one.");
    await openApp(page);
    for (const view of VIEWS.slice(1)) {
      await gotoView(page, view);
      await expect(page.getByText("Select or start a mission to use this view.")).toBeVisible();
    }
  });

  test("selecting the governed demo mission connects the live stream and shows its stage", async ({
    page,
  }) => {
    describeTest(
      "Pick the seeded demo mission: the stage pill shows EXECUTION and the live badge turns to connected.",
    );
    await openApp(page);
    await selectMission(page, seedIds().demo);
    await expect(page.getByTestId("connection-badge")).toHaveAttribute("data-state", "connected");
    await expect(page.getByTestId("connection-badge")).toHaveText("Live: connected");
    await expect(page.getByTestId("stage-pill")).toHaveText("EXECUTION");
    await pause(page, 800);
  });

  test("each of the eight views renders its own page from the sidebar", async ({ page }) => {
    describeTest(
      "Click through Mission Control, Workforce, Task Explorer, Knowledge Hub, Issues & Permissions, Verification & Replay, Guardian & Logs and Agent Network.",
    );
    await openApp(page);
    await selectMission(page, seedIds().demo);
    for (const view of VIEWS) {
      await gotoView(page, view);
      await expect(
        page.getByRole("heading", { name: HEADINGS[view], level: 2 }),
      ).toBeVisible();
      await pause(page, 600);
    }
  });

  test("the active sidebar entry is marked with aria-current and only one at a time", async ({
    page,
  }) => {
    describeTest("Exactly one sidebar button carries aria-current=page and it follows navigation.");
    await openApp(page);
    await selectMission(page, seedIds().demo);
    const nav = page.getByRole("navigation", { name: "Mission Control sections" });
    for (const view of VIEWS) {
      await gotoView(page, view);
      await expect(nav.locator('[aria-current="page"]')).toHaveCount(1);
      await expect(nav.locator('[aria-current="page"]')).toHaveText(view);
    }
  });

  test("the mission switcher lists seeded missions and switching changes the stage pill", async ({
    page,
  }) => {
    describeTest("Switch between a mission in EXECUTION and one still in BROAD_RESEARCH.");
    const ids = seedIds();
    await openApp(page);
    await selectMission(page, ids.demo);
    await expect(page.getByTestId("stage-pill")).toHaveText("EXECUTION");
    await selectMission(page, ids.gate);
    await expect(page.getByTestId("stage-pill")).toHaveText("BROAD_RESEARCH");
    await selectMission(page, ids.empty);
    await expect(page.getByTestId("stage-pill")).toHaveText("DRAFT");
  });
});
