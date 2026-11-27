const { chromium } = require("playwright");
const assert = require("node:assert/strict");
(async () => {
  const fixture = process.argv[2];
  if (!fixture) throw new Error("Usage: node scripts/check-browser.cjs SYNTHETIC_ARCHIVE.zip");
  const channel = process.env.SPOOLIFY_SMOKE_BROWSER || "msedge";
  const browser = await chromium.launch({ channel, headless: true });
  try {
    for (const [width, height, timezoneId] of [[1440, 900, "Europe/London"], [390, 844, "Pacific/Auckland"]]) {
      const context = await browser.newContext({ viewport: { width, height }, timezoneId });
      const page = await context.newPage();
      const errors = [];
      page.on("pageerror", error => errors.push(error.message));
      page.setDefaultTimeout(15000);
      const user = "releaseuser";
      const password = "test-password-only";
      const url = "http://127.0.0.1:18763";
      if (width === 1440) {
        await page.goto(url + "/setup");
        await page.locator("#setup-token").fill("synthetic-setup-token");
        await page.locator("#username").fill(user);
        await page.locator("#password").fill(password);
        await page.locator("#confirm").fill(password);
        await page.locator("#setup-btn").click();
        await page.locator("#start-btn").click();
        await page.locator("#archive-zip").setInputFiles(fixture);
        await page.locator("#to-step-4").click();
        const imported = page.waitForResponse(r => r.url().endsWith("/onboarding/import-zip"));
        await page.locator("#import-zip-btn").click();
        assert.equal((await imported).status(), 200);
      } else {
        await page.goto(url + "/login");
        await page.locator("#username").fill(user);
        await page.locator("#password").fill(password);
        await page.locator("#login-btn").click();
        await page.waitForURL("**/dashboard");
      }
      await page.goto(url + "/dashboard");
      await page.waitForFunction(() => document.querySelector("#metric-plays")?.textContent.trim() === "6");
      const archiveDetails = page.locator("#spotify-sync-details");
      await archiveDetails.locator("summary").click();
      await page.locator("#archive-coverage").waitFor({ state: "visible" });
      assert.match(await page.locator("#archive-coverage").textContent(), /Archive covers through/);
      const reminder = page.locator("#archive-reminder");
      if (width === 1440) {
        await reminder.getByRole("button", { name: "Snooze 30 days" }).click();
        await reminder.waitFor({ state: "hidden" });
        assert.match(await page.getByRole("status").filter({ hasText: "Archive reminder" }).textContent(), /snoozed for 30 days/);
      } else {
        await reminder.waitFor({ state: "hidden" });
      }
      for (const name of ["trends", "artists", "tracks", "time", "wrapped", "overview"]) {
        await page.locator('[data-tab="' + name + '"]').click();
        await page.locator("#" + name + "-tab").waitFor();
      }
      const overflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth);
      await page.goto(url + "/wrapped");
      await page.locator("#content").waitFor();
      assert.equal((await page.request.get(url + "/auth/me")).status(), 200);
      await page.request.post(url + "/auth/logout");
      assert.equal((await page.request.get(url + "/auth/me")).status(), 401);
      assert.deepEqual(errors, []);
      assert.equal(overflow, false, "dashboard exceeds viewport");
      console.log(width + "x" + height + " " + timezoneId + " passed");
      await context.close();
    }
  } finally {
    await browser.close();
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
