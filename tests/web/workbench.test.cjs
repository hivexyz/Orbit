// With Chrome installed: npm install --no-save --no-package-lock --prefix tests/web playwright-core@1.59.1
// node --test tests/web/workbench.test.cjs
const { after, before, test } = require("node:test");
const assert = require("node:assert/strict");
const path = require("node:path");
const { chromium } = require("playwright-core");

const web = path.resolve(__dirname, "../../src/orbit/web");
let browser;
before(async () => { browser = await chromium.launch({ channel: "chrome" }); });
after(async () => { await browser?.close(); });

async function workbench(t, { onMessage, configured = true } = {}) {
  const page = await browser.newPage();
  t.after(() => page.close());
  page.setDefaultTimeout(4000);
  const conversation = {
    id: "chat", kind: "conversation", status: "completed", agent_name: "个人助手",
    text: "**需求**\n请总结", output: [
      "派给**调研员**（任务号 `work_123`）", "", "- 一", "- 二", "",
      "[来源](https://example.org) [危险](javascript:alert(1))",
      "<img src=x onerror=alert(1)> ![远程图片](https://example.org/a.png)", "",
      "```js", "x".repeat(500), "```", "", "| 名称 | 值 |", "|---|---|", "| 示例 | 1 |",
    ].join("\n"),
  };
  const tasks = [conversation, ...Array.from({ length: 35 }, (_, i) => ({
    id: String(i), kind: "employee", agent_name: "调研员", status: "completed", text: "调研任务 " + i,
  }))];
  const agents = ["个人助手", "产品经理", "工程师", "调研员"].map((name, i) => ({
    enabled: configured || i !== 0, data: { name, personal: i === 0 },
  }));
  await page.route("**/*", route => {
    const request = route.request();
    const url = new URL(request.url());
    if (url.origin !== "http://orbit.test") return route.abort();
    if (url.pathname === "/") return route.fulfill({ path: path.join(web, "index.html") });
    if (url.pathname.startsWith("/assets/")) {
      return route.fulfill({ path: path.join(web, url.pathname.slice(8)) });
    }
    switch (url.pathname) {
      case "/v1/personal/status": return route.fulfill({ json: { model: "test", model_configured: configured } });
      case "/v1/personal/inventory": return route.fulfill({ json: { agents } });
      case "/v1/personal/tasks": return route.fulfill({ json: { tasks } });
      case "/v1/personal/messages": return onMessage(route, tasks);
      default: return route.abort();
    }
  });
  await page.goto("http://orbit.test/");
  await page.locator("#message").waitFor();
  return page;
}

test("chat renders Markdown without injecting HTML or loading remote images", async t => {
  const page = await workbench(t);
  assert.equal(await page.locator(".user strong").textContent(), "需求");
  const reply = page.locator(".assistant .body");
  assert.equal(await reply.locator("strong").textContent(), "调研员");
  assert.equal(await reply.locator("li").count(), 2);
  assert.equal(await reply.locator("code").first().textContent(), "work_123");
  assert.equal(await reply.locator("pre code").count(), 1);
  assert.equal(await reply.locator("td").count(), 2);
  assert.equal(await reply.locator("img, script, [onerror]").count(), 0);
  assert.match(await reply.textContent(), /<img src=x/);
  assert.deepEqual(await reply.locator("a").evaluateAll(links => links.map(a => a.href)), ["https://example.org/"]);
  assert.equal(await reply.locator("a").getAttribute("rel"), "noopener noreferrer");
});

test("only plain Enter submits, once, preserving a new draft and task scroll", async t => {
  const sent = [];
  let release;
  const pending = new Promise(resolve => { release = resolve; });
  const page = await workbench(t, { async onMessage(route, tasks) {
    sent.push(route.request().postDataJSON().text);
    await pending;
    tasks[0].output = "更新完成";
    await route.fulfill({ status: 202, json: {} });
  } });
  const input = page.locator("#message");
  const rail = page.locator(".task-list");
  await rail.evaluate(el => { el.scrollTop = 240; });
  await input.fill("   ");
  await input.press("Enter");
  await input.fill("第一行");
  await input.dispatchEvent("keydown", { key: "Enter", isComposing: true });
  await input.dispatchEvent("keydown", { key: "Enter", repeat: true });
  await input.press("Shift+Enter");
  await input.pressSequentially("second");
  assert.equal(await input.inputValue(), "第一行\nsecond");
  await input.press("Enter");
  await input.press("Enter");
  await input.fill("新草稿");
  release();
  await page.getByText("更新完成", { exact: true }).waitFor();
  assert.deepEqual(sent, ["第一行\nsecond"]);
  assert.equal(await input.inputValue(), "新草稿");
  assert.equal(await rail.evaluate(el => el.scrollTop), 240);
});

test("failed messages can be retried from the send button", async t => {
  let attempts = 0;
  const page = await workbench(t, { onMessage: route => ++attempts === 1
    ? route.fulfill({ status: 503, json: { detail: "请重试" } })
    : route.fulfill({ status: 202, json: {} }) });
  const input = page.locator("#message");
  const button = page.locator("#message-form button");
  await input.fill("保留草稿");
  await input.press("Enter");
  await page.locator("#notice.error").waitFor();
  assert.equal(await input.inputValue(), "保留草稿");
  await button.click();
  await page.waitForFunction(() => document.querySelector("#message").value === "");
  assert.equal(attempts, 2);
});

test("long task lists scroll locally across viewport sizes", async t => {
  const page = await workbench(t);
  for (const [width, height] of [[1868, 895], [1280, 720], [920, 600], [390, 844]]) {
    await page.setViewportSize({ width, height });
    const size = await page.evaluate(() => {
      const list = document.querySelector(".task-list");
      list.scrollTop = list.scrollHeight;
      return {
        scroll: list.scrollTop, width: document.documentElement.scrollWidth,
        height: document.documentElement.scrollHeight,
        composer: document.querySelector(".composer").getBoundingClientRect().bottom,
      };
    });
    assert.ok(size.scroll > 0, `task list did not scroll at ${width}px`);
    assert.equal(size.width, width);
    if (width > 850) {
      assert.equal(size.height, height);
      assert.ok(size.composer <= height);
    }
  }
});

test("configuration banners leave the composer and tasks accessible on short screens", async t => {
  const page = await workbench(t, { configured: false });
  await page.setViewportSize({ width: 1000, height: 480 });
  assert.equal(await page.locator(".banner").count(), 2);
  assert.ok(await page.locator(".composer").evaluate(el => el.getBoundingClientRect().bottom <= innerHeight));
  assert.ok(await page.locator(".task-list").evaluate(el => el.clientHeight >= el.firstElementChild.offsetHeight));
});
