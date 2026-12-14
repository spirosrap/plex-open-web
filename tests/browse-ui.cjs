// Run with node --test tests/browse-ui.cjs and Playwright + Chromium installed.
// All requests are intercepted. This test never contacts a Plex server.
const { test } = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require("playwright");

const library = { key: "1", title: "Movies", type: "movie" };
const movie = {
  ratingKey: "42", type: "movie", title: "Midnight screening",
  viewOffset: 60000, duration: 600000,
};
const results = { totalSize: 1, items: [movie] };

test("Fix Match follows a merged movie and removes the duplicate card", async (t) => {
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(5000);
  const merged = { ...movie, ratingKey: "81", title: "Original release", guid: "plex://movie/abc" };
  const before = { totalSize: 2, items: [movie, merged] };
  const after = { totalSize: 1, items: [merged] };
  const failures = [];
  let matched = false;
  const lookups = [];
  page.on("pageerror", (error) => failures.push(error.message));
  page.on("dialog", (dialog) => dialog.accept());
  await page.route("**/*", async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    switch (url.pathname) {
      case "/":
      case "/app.js":
      case "/styles.css":
      case "/icons.svg":
      case "/open-air-cinema.webp":
        return route.fulfill({
          path: path.join(__dirname, "../static", url.pathname === "/" ? "index.html" : url.pathname),
        });
      case "/api/bootstrap":
        return route.fulfill({ json: {
          authenticated: true, libraries: [library],
          browse: { library: library.key, genres: [], page: before },
        } });
      case "/api/library/1":
      case "/api/metadata-batch":
        return route.fulfill({ json: matched ? after : before });
      case "/api/metadata/42":
      case "/api/metadata/81":
        if (matched) lookups.push(url.pathname);
        if (matched && url.pathname === "/api/metadata/42") return route.fulfill({ status: 410 });
        return route.fulfill({ json: { item: matched ? merged : movie } });
      case "/api/media-match":
        if (request.method() === "GET") {
          return route.fulfill({ json: { results: [
            { name: merged.title, type: "movie", guid: merged.guid, year: 1999 },
          ] } });
        }
        matched = true;
        return route.fulfill({ json: { ok: true, ratingKey: merged.ratingKey, item: merged } });
      default:
        failures.push(url.pathname);
        return route.abort();
    }
  });
  await page.goto("https://plex.test/");
  await page.locator(".poster-button").first().click();
  await page.click("#details-manage summary");
  await page.click("#details-fix-match");
  await page.click(".match-use");
  await page.waitForSelector("#match-dialog", { state: "hidden" });
  assert.deepEqual(lookups, ["/api/metadata/81"]);
  assert.equal(await page.innerText("#details-title"), merged.title);
  assert.equal(await page.locator(".media-card").count(), 1);
  assert.equal(await page.locator(".media-card h3").innerText(), merged.title);
  assert.deepEqual(failures, []);
});

for (const width of [390, 1440]) {
  test(`browsing at ${width}px`, async (t) => {
    const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
    t.after(() => browser.close());
    const page = await browser.newPage({
      viewport: { width, height: 844 },
      hasTouch: width === 390,
    });
    page.setDefaultTimeout(5000);
    const failures = [];
    page.on("pageerror", (error) => failures.push(error.message));

    let releaseRow;
    const pendingRow = new Promise((resolve) => { releaseRow = resolve; });
    let rowRequests = 0;
    await page.route("**/*", async (route) => {
      const url = new URL(route.request().url());
      switch (url.pathname) {
        case "/":
        case "/app.js":
        case "/styles.css":
        case "/icons.svg":
        case "/open-air-cinema.webp":
          return route.fulfill({
            path: path.join(__dirname, "../static", url.pathname === "/" ? "index.html" : url.pathname),
          });
        case "/api/bootstrap":
          return route.fulfill({ json: {
            authenticated: true, libraries: [library],
            browse: { library: library.key, genres: [], page: results },
          } });
        case "/api/library/1":
          if (url.searchParams.get("view") === "continue") {
            rowRequests++;
            await pendingRow;
          }
          return route.fulfill({ json: results });
        case "/api/metadata-batch":
          return route.fulfill({ json: results });
        case "/api/metadata/42":
          return route.fulfill({ json: { item: movie } });
        case "/api/search":
          return route.fulfill({ json: { items: [] } });
        default:
          failures.push(url.pathname);
          return route.abort();
      }
    });

    await page.goto("https://plex.test/");
    const poster = page.locator(".poster-button");
    await poster.waitFor();
    const before = await poster.boundingBox();
    releaseRow();
    const resume = page.getByRole("button", { name: /Resume Midnight screening, 9 min left/ });
    await resume.waitFor();
    assert.equal((await poster.boundingBox()).y, before.y);
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
    assert.equal(await poster.locator(".poster-fallback").innerText(), "M");

    if (width === 390) await page.click("#search-toggle");
    await page.fill("#search-input", "nothing");
    await page.press("#search-input", "Enter");
    await page.waitForSelector(".library.nested");
    assert.equal(await resume.isVisible(), false);
    await page.click("#search-clear");
    await resume.waitFor();
    await page.click("#settings");
    await page.uncheck("#show-continue");
    await page.click("#settings-close");
    const previousRequests = rowRequests;
    await page.reload();
    await poster.waitFor();
    assert.equal(await page.isVisible("#continue-section"), false);
    assert.equal(rowRequests, previousRequests);
    assert.deepEqual(failures, []);
  });
}
