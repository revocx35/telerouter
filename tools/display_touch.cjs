// From the repository root, run with Node.js, playwright-core and Chromium (CHROME points to its executable).
const { chromium } = require("playwright-core"),
  assert = require("node:assert");
(async () => {
  const browser = await chromium.launch({ executablePath: process.env.CHROME });
  try {
    const page = await browser.newPage({ hasTouch: true, viewport: { width: 1280, height: 800 } });
    page.setDefaultTimeout(2500);
    page.on("pageerror", console.error);
    const { PAGE, CSS, JS } = JSON.parse(
      require("child_process").execFileSync("python3", [
        "-c",
        "from client.telerouter_client.display import PAGE,CSS,JS; import json;print(json.dumps(dict(PAGE=PAGE,CSS=CSS,JS=JS)))",
      ]),
    );
    await page.route("http://localhost/**", (r) =>
      r.fulfill({
        contentType: "text/html",
        body: PAGE.replace(/<script .*<\/script>/, "").replace(/<link rel="stylesheet".*>/, ""),
      }),
    );
    await page.goto("http://localhost/");
    await page.addStyleTag({ content: CSS });
    await page.evaluate(
      () =>
        (window.EventSource = class {
          constructor() {
            window.stream = this;
          }
        }),
    );
    await page.addScriptTag({ content: JS.replace("/* ignore a bad frame */", "throw e") });
    const tools = ["claude", "codex", "antigravity"].map((provider, i) => ({
      provider,
      name: ["Claude Code", "Codex", "Antigravity"][i],
      tokens: 100000,
      cost: 45,
      series: [1, 2, 3, 4 + i, 5, 6, 7],
      windows: [{ label: "Weekly", used: 30 }],
    }));
    const panels = [
      { kind: "usage", id: "u", usage_show: "both", x: 58, y: 0, w: 42, h: 54, font_size: 2 },
      { kind: "calendar", view: "month", id: "c", x: 0, y: 20, w: 58, h: 80, font_size: 1.3 },
    ];
    const ev = {
      type: "snapshot",
      screen: { panels, header: true, clock: { show: true, x: 31, y: 10, size: 15, seconds: true }, accent: "#66bbff" },
      usage: {
        u: { enabled: true, history: { first: "2026-12-21", days: 7, metric: "cost", tools }, accounts: tools },
      },
      calendars: {
        c: {
          today: "2026-12-21",
          days: Array.from({ length: 10 }, (_, i) => ({
            date: "2026-12-" + (21 + i),
            items: i
              ? []
              : Array.from({ length: 22 }, (_, k) => ({
                  kind: "event",
                  time: "13:00",
                  end: "14:00",
                  title: "Event " + k,
                })),
          })),
        },
      },
    };
    const send = () => page.evaluate((data) => stream.onmessage({ data: JSON.stringify(data) }), ev);
    await send();
    const tap = (s) => page.locator(s).first().tap();
    await tap(".us-chart svg");
    assert.match(await page.innerText(".us-summary"), /6\.00/);
    const limits = page.getByRole("button", { name: "Limits" });
    const history = page.getByRole("button", { name: "History" });
    assert.equal(await limits.evaluate((b) => getComputedStyle(b).cursor), "none");
    const rect = await limits.boundingBox();
    assert(rect.y > 300 && rect.width >= 90 && rect.width <= 110 && rect.height <= 40);
    await tap(".us-chart svg");
    await page.waitForSelector(".us-cols");
    await history.tap();
    await page.mouse.move(rect.x + 20, rect.y + 20);
    await page.mouse.down();
    assert.equal(await limits.getAttribute("aria-pressed"), "true");
    await page.mouse.up();
    await history.tap();
    await page.touchscreen.tap(rect.x + 20, rect.y - 2);
    assert.equal(await limits.getAttribute("aria-pressed"), "true");
    await history.tap();
    await limits.tap();
    await limits.click();
    assert.equal(await limits.getAttribute("aria-pressed"), "true");
    await history.tap();
    await page.waitForSelector(".us-chart");
    await limits.click();
    await send();
    assert.equal(await page.locator(".us-win").count(), 3);
    await tap(".us-cols");
    await page.waitForSelector(".us-chart");
    for (const view of ["month", "agenda"]) {
      panels[1].view = view;
      await send();
      await tap(view === "month" ? ".mon-day" : ".cal-day");
      assert.match(await page.innerText(".day-list"), /Event 21/);
      await tap(".day-bar button:nth-of-type(2)");
      assert.match(await page.innerText(".day-list"), /Nothing planned/);
      await tap(".day-bar button:last-child");
      assert(await page.isHidden(".day-detail"));
    }
    console.log("touch checks passed");
  } finally {
    await browser.close();
  }
})();
