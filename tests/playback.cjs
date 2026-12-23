// Optional browser regression test. Run node tests/playback.cjs from the checkout
// with Chrome and playwright-core on NODE_PATH. No recorder or credentials needed.
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { test } = require("node:test");
const { chromium } = require("playwright-core");
const { buildSync } = require("../ui/node_modules/esbuild");

const bundle = buildSync({
  stdin: {
    contents: `
      import {createRoot} from 'react-dom/client';
      import Player from './RecordingPlayer';
      window.root = createRoot(document.getElementById("root"));
      root.render(<Player clip={{...rows[0],continuous:true}} cameras={[]} />);
    `,
    loader: "tsx",
    resolveDir: process.cwd() + "/ui/src",
  },
  jsx: "automatic",
  define: { "process.env.NODE_ENV": '"production"' },
  bundle: true,
  write: false,
}).outputFiles[0].text;
const sample = JSON.parse(
  execFileSync(
    ".venv/Scripts/python.exe",
    [
      "-c",
      `
import base64, io, json
from taposync.media import ffmpeg
from taposync.recordings import fragment
raw = ffmpeg("-f", "lavfi", "-i", "testsrc2=size=160x96:rate=15",
             "-f", "lavfi", "-i", "sine=sample_rate=32000",
             "-t", 6, "-c:v", "libx264", "-g", 15, "-c:a", "aac",
             "-movflags", "frag_keyframe+delay_moov+default_base_moof",
             "-f", "mp4", "pipe:1")
res = fragment(io.BytesIO(raw))
print(json.dumps(dict(raw=base64.b64encode(raw).decode(),
    timeline=base64.b64encode(res.body).decode(), codecs=res.headers["X-Codecs"])))
`,
    ],
    { maxBuffer: 4 * 1024 ** 2 },
  ),
);

test("recording playback", async (t) => {
  const browser = await chromium.launch({
    channel: "chrome",
    args: ["--autoplay-policy=no-user-gesture-required"],
  });
  t.after(() => browser.close());
  async function mount(t, mode) {
    const page = await browser.newPage({
      isMobile: true,
      viewport: { width: 420, height: 920 },
    });
    t.after(() => page.close());
    page.setDefaultTimeout(12000);
    const rows = Array.from({ length: 6 }, (_, i) => ({
      id: i + 1,
      cam: "test",
      start: 1600000000 + i * 6,
      seconds: 6,
      size: 7e6,
    }));
    const requests = [];
    const errors = [];
    page.on("pageerror", (err) => errors.push(err.message));
    t.after(() => assert.deepEqual(errors, []));
    await page.route("**/*", async (route) => {
      const url = new URL(route.request().url());
      if (url.pathname === "/")
        return route.fulfill({
          contentType: "text/html",
          body: '<div id="root"></div>',
        });
      if (url.pathname === "/api/clips") {
        const tie = Number(url.searchParams.get("tie"));
        return route.fulfill({ json: rows.slice(tie, tie + 1) });
      }
      if (!url.pathname.startsWith("/api/media/")) return route.abort();
      const id = Number(url.pathname.split("/")[3]);
      const timeline = url.searchParams.has("timeline");
      requests.push((timeline ? "t" : "o") + id);
      return route.fulfill({
        contentType: "video/mp4",
        headers: { "X-Codecs": sample.codecs },
        body: Buffer.from(timeline ? sample.timeline : sample.raw, "base64"),
      });
    });
    await page.goto("http://localhost/");
    await page.evaluate(
      ({ rows, mode }) => {
        window.rows = rows;
        if (mode === "native") window.MediaSource = undefined;
        if (mode === "reject") {
          let appends = 0;
          const append = SourceBuffer.prototype.appendBuffer;
          SourceBuffer.prototype.appendBuffer = function (data) {
            if (++appends === 2) throw Error("Simulated append failure");
            return append.call(this, data);
          };
        }
      },
      { rows, mode },
    );
    await page.addScriptTag({ content: bundle });
    await page.waitForFunction(
      () => document.querySelector("video")?.currentTime > 0,
    );
    return { page, requests };
  }

  for (const mode of ["timeline", "reject", "native"]) {
    await t.test(mode, async (t) => {
      const { page, requests } = await mount(t, mode);
      await page.waitForFunction(
        () => !document.querySelector(".player-tools button.icon").disabled,
      );
      await page.getByText("8×", { exact: true }).click();
      await page.waitForFunction(
        () =>
          document.querySelector("video").ended &&
          document.querySelector("a").href.includes("/6/"),
      );
      assert.deepEqual(
        requests,
        {
          timeline: ["t1", "t2", "t3", "t4", "t5", "t6"],
          reject: ["t1", "t2", "o2", "o3", "o4", "o5", "o6"],
          native: ["o1", "o2", "o3", "o4", "o5", "o6"],
        }[mode],
      );
    });
  }
  await t.test(
    "fallback keeps position and preloads in standard mode",
    async (t) => {
      const { page, requests } = await mount(t, "timeline");
      await page.waitForFunction(
        () => document.querySelector("video").currentTime > 1,
      );
      await page.evaluate(() => {
        const video = document.querySelector("video");
        window.before = video.currentTime;
        video.addEventListener(
          "playing",
          () => {
            window.resumed = video.currentTime;
          },
          { once: true },
        );
        video.dispatchEvent(new Event("error"));
      });
      await page.waitForFunction(() => window.resumed !== undefined);
      assert.ok(
        await page.evaluate(
          () => Math.abs(window.resumed - window.before) < 0.25,
        ),
      );
      await page.waitForFunction(
        () => !document.querySelector(".player-tools button.icon").disabled,
      );
      await page.waitForFunction(() =>
        performance
          .getEntriesByType("resource")
          .some(
            (entry) =>
              entry.name.includes("/api/media/2/video") &&
              !entry.name.includes("timeline"),
          ),
      );
      assert.deepEqual(requests, ["t1", "t2", "o1", "o2"]);
      await page.locator(".player-tools button.icon").click();
      await page.waitForFunction(() =>
        document.querySelector("a").href.includes("/2/"),
      );
      assert.equal(requests.filter((r) => r === "o2").length, 1);
    },
  );
});
