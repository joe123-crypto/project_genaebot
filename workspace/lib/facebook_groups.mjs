// Drives a headless Chromium signed in to Facebook, for one operation per run.
//
//   node facebook_groups.mjs < request.json > result.json
//
// Request: {"op": "status" | "groups" | "post", "statePath": ".../state.json",
//           "screenshotDir": "...", "limit": 200,                          (groups)
//           "groupId": "123", "text": "...", "images": [{"path", "contentType",
//           "filename"}], "dryRun": false}                                  (post)
// Result:  {"ok": true, "result": {...}}
//       or {"ok": false, "kind": "session" | "blocked" | "page" | "uncertain" | "usage", "error": "...",
//           "screenshot": "..." | null}
//
// "session" means Facebook wants the account to sign in again (or pass a
// security check); "blocked" means Facebook is refusing the action; "page" means
// a step did not find what it expected, most often because Facebook changed its
// markup -- the screenshot shows where; "uncertain" means Post was clicked but
// Facebook never confirmed it, so the post may exist. Nothing here retries: that
// is the caller's decision, and for a post the answer is never.
//
// The session is a Playwright storageState file (facebook_lines.py). A run that
// ends signed in writes the refreshed cookies back, so a session does not age
// out while it is in use. The locators assume Facebook's English interface.
//
// playwright-core is loaded from GENAIE_PLAYWRIGHT_CORE (the image installs it
// outside the volume, beside its pinned Chromium); this file has no other
// dependency.

import { chmod, mkdir, rename } from "node:fs/promises";
import path from "node:path";
import { pathToFileURL } from "node:url";

export const FACEBOOK_URL = "https://www.facebook.com";
const DEFAULT_PLAYWRIGHT = "/usr/local/lib/genaie/playwright/node_modules/playwright-core/index.mjs";
const NOT_GROUPS = new Set(["joins", "feed", "discover", "create", "notifications", "search", "your_groups", "category"]);
const GROUP_ID = /^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$/;
const IMAGE_TYPES = new Set(["image/jpeg", "image/png", "image/webp"]);

export class DriverError extends Error {
  constructor(kind, message, screenshot = null) {
    super(message);
    this.kind = kind;
    this.screenshot = screenshot;
  }
}

/** Checks a request's shape; throws DriverError("usage") when it is wrong. */
export function parseRequest(request) {
  const usage = (message) => new DriverError("usage", message);
  if (!request || typeof request !== "object" || Array.isArray(request)) throw usage("The request must be an object.");
  const { op, statePath } = request;
  if (!["status", "groups", "post", "verify"].includes(op)) throw usage("op must be status, groups, verify or post.");
  if (typeof statePath !== "string" || !path.isAbsolute(statePath)) throw usage("statePath must be an absolute path.");
  const parsed = {
    op,
    statePath,
    screenshotDir: typeof request.screenshotDir === "string" && path.isAbsolute(request.screenshotDir) ? request.screenshotDir : null,
    facebookUrl: typeof request.facebookUrl === "string" && /^https?:\/\//.test(request.facebookUrl) ? request.facebookUrl.replace(/\/+$/, "") : FACEBOOK_URL,
  };
  if (op === "groups") {
    const limit = request.limit ?? 500;
    if (!Number.isInteger(limit) || limit < 1 || limit > 2000) throw usage("limit must be 1-2000.");
    parsed.limit = limit;
  }
  if (op === "verify") {
    if (typeof request.groupId !== "string" || !GROUP_ID.test(request.groupId)) throw usage("groupId is not a Facebook group id.");
    parsed.groupId = request.groupId;
  }
  if (op === "post") {
    if (typeof request.groupId !== "string" || !GROUP_ID.test(request.groupId)) throw usage("groupId is not a Facebook group id.");
    if (typeof request.text !== "string" || !request.text.trim() || request.text.length > 60000) throw usage("text is required.");
    const images = request.images ?? [];
    if (!Array.isArray(images) || images.length > 10) throw usage("images must be a list of at most 10.");
    for (const image of images) {
      if (!image || typeof image.path !== "string" || !path.isAbsolute(image.path) || !IMAGE_TYPES.has(image.contentType)
          || typeof image.filename !== "string" || !image.filename) {
        throw usage("Each image needs an absolute path, a JPEG, PNG or WebP contentType and a filename.");
      }
    }
    Object.assign(parsed, { groupId: request.groupId, text: request.text, images, dryRun: request.dryRun === true });
  }
  if (request.expiresAt !== undefined) {
    if (!Number.isFinite(request.expiresAt) || request.expiresAt <= 0) throw usage("expiresAt must be a timestamp in milliseconds.");
    parsed.expiresAt = request.expiresAt;
  }
  return parsed;
}

/** Groups from the links on Facebook's "your groups" page: [{href, text}] -> [{id, name, url}]. */
export function groupsFromLinks(links, root = FACEBOOK_URL) {
  const groups = new Map();
  for (const { href, text } of links) {
    const match = /\/groups\/([^/?#]+)\/?(?:[?#]|$)/.exec(href || "");
    if (!match || NOT_GROUPS.has(match[1].toLowerCase())) continue;
    let id;
    try {
      id = decodeURIComponent(match[1]);
    } catch {
      continue;
    }
    if (!GROUP_ID.test(id)) continue;
    const clean = String(text || "").trim();
    // The link's text runs the name into Facebook's activity line ("Jobs HarareLast
    // active 20 minutes ago"), with or without a line break between them.
    const first = clean.split("\n")[0].replace(/\s*Last active\b.*$/i, "").trim();
    const name = /^(view group|visit|see more)$/i.test(first) ? "" : first.slice(0, 200);
    const known = groups.get(id);
    if (!known || name.length > known.name.length) groups.set(id, { id, name, url: `${root}/groups/${match[1]}/` });
  }
  return [...groups.values()].filter((group) => group.name);
}

/** Whether a page address is Facebook asking the account to sign in or pass a check. */
export function isSignInPage(url) {
  try {
    return /^\/(login|checkpoint|recover)/.test(new URL(url).pathname);
  } catch {
    return false;
  }
}

const BLOCKED_TEXT = /you can.t use this feature right now|temporarily blocked|you.re temporarily restricted/i;
const PENDING_TEXT = /pending (admin )?approval|submitted for (admin )?review|will be reviewed by (an )?admin/i;

async function loadPlaywright() {
  const location = process.env.GENAIE_PLAYWRIGHT_CORE || DEFAULT_PLAYWRIGHT;
  try {
    return await import(pathToFileURL(location).href);
  } catch (error) {
    throw new DriverError("usage", `playwright-core is not installed at ${location} (${error.message.split("\n")[0]}).`);
  }
}

export async function run(rawRequest) {
  const request = parseRequest(rawRequest);
  const { chromium } = await loadPlaywright();
  const browser = await chromium.launch({ headless: true });
  let page = null;
  try {
    const context = await browser.newContext({ storageState: request.statePath, locale: "en-US", viewport: { width: 1280, height: 900 } });
    page = await context.newPage();
    const userId = async () => (await context.cookies(request.facebookUrl)).find((c) => c.name === "c_user")?.value ?? null;
    const checkSession = async () => {
      if (isSignInPage(page.url()) || !(await userId())) {
        throw new DriverError("session", "Facebook asked this account to sign in again (or pass a security check).");
      }
      const blocked = page.getByText(BLOCKED_TEXT).first();
      if (await blocked.isVisible().catch(() => false)) {
        throw new DriverError("blocked", `Facebook is blocking this account: "${(await blocked.innerText()).trim().slice(0, 200)}"`);
      }
    };

    let result;
    if (request.op === "status") {
      await page.goto(`${request.facebookUrl}/`, { waitUntil: "domcontentloaded" });
      await checkSession();
      result = { signedIn: true, userId: await userId() };
    } else if (request.op === "groups") {
      result = { groups: await listGroups(page, request, checkSession) };
    } else if (request.op === "verify") {
      const groupUrl = `${request.facebookUrl}/groups/${encodeURIComponent(request.groupId)}/`;
      await page.goto(groupUrl, { waitUntil: "domcontentloaded" });
      await checkSession();
      const opener = page.getByRole("button", { name: /^(write something|what.s on your mind|create a public post)/i })
        .or(page.locator('[role="button"]:has-text("Write something")')).first();
      const composer = await opener.waitFor({ state: "visible", timeout: 20000 }).then(() => true, () => false);
      const joined = await page.getByRole("button", { name: /^joined$/i }).first().isVisible().catch(() => false);
      const actualUrl = new URL(page.url());
      const sameGroup = actualUrl.pathname.replace(/\/$/, "") === `/groups/${request.groupId}`;
      const validated = composer && joined && sameGroup;
      // No opener click, draft, upload or publication occurs during preflight.
      result = { validated, groupUrl, actualUrl: actualUrl.href, membershipConfirmed: joined,
        reason: validated ? null : !sameGroup ? "The group URL redirected; verify the destination identity before posting."
          : !joined ? "Group membership could not be confirmed. Verify membership before posting."
          : "No post box was found. Check posting permissions." };
    } else {
      result = await post(page, request, checkSession);
    }
    await saveState(context, request.statePath, await userId());
    return result;
  } catch (error) {
    if (error instanceof DriverError && !["page", "uncertain"].includes(error.kind)) throw error;
    const shot = page ? await screenshot(page, request.screenshotDir, request.op === "post" ? `post-${request.groupId}` : request.op) : null;
    if (error instanceof DriverError) throw new DriverError(error.kind, error.message, shot);
    throw new DriverError("page", String(error?.message || error).split("\n")[0], shot);
  } finally {
    await browser.close().catch(() => {});
  }
}

async function listGroups(page, request, checkSession) {
  await page.goto(`${request.facebookUrl}/groups/joins/?nav_source=tab`, { waitUntil: "domcontentloaded" });
  await checkSession();
  const links = new Map();
  // The list loads as it scrolls: stop after three scrolls that add nothing.
  for (let stale = 0; stale < 3; ) {
    await page.waitForTimeout(1500);
    const before = links.size;
    for (const link of await page.$$eval('a[href*="/groups/"]', (anchors) =>
      anchors.map((a) => ({ href: a.href, text: (a.textContent || a.getAttribute("aria-label") || "").trim() })))) {
      const known = links.get(link.href);
      if (!known || link.text.length > known.length) links.set(link.href, link.text);
    }
    if (groupsFromLinks([...links].map(([href, text]) => ({ href, text })), request.facebookUrl).length >= request.limit) break;
    stale = links.size === before ? stale + 1 : 0;
    await page.mouse.wheel(0, 4000);
  }
  return groupsFromLinks([...links].map(([href, text]) => ({ href, text })), request.facebookUrl).slice(0, request.limit);
}

export async function post(page, request, checkSession) {
  const groupUrl = `${request.facebookUrl}/groups/${encodeURIComponent(request.groupId)}/`;
  await page.goto(groupUrl, { waitUntil: "domcontentloaded" });
  await checkSession();

  const opener = page
    .getByRole("button", { name: /^(write something|what.s on your mind|create a public post)/i })
    .or(page.locator('[role="button"]:has-text("Write something")'))
    .first();
  await opener.waitFor({ state: "visible", timeout: 20000 }).catch(() => {
    throw new DriverError("page", "No post box in this group: is the account a member, and does the group allow member posts?");
  });
  await opener.click();

  const dialog = page.getByRole("dialog").filter({ has: page.getByRole("textbox") }).last();
  const box = dialog.getByRole("textbox").first();
  await box.waitFor({ state: "visible", timeout: 15000 });
  await box.click();
  for (const [i, line] of request.text.replace(/\r\n/g, "\n").split("\n").entries()) {
    if (i > 0) await page.keyboard.press("Shift+Enter");
    if (line) await page.keyboard.insertText(line);
  }

  if (request.images.length) {
    let input = dialog.locator('input[type="file"]');
    if ((await input.count()) === 0) {
      await dialog.getByRole("button", { name: /photo\/video/i }).first().click();
      input = dialog.locator('input[type="file"]');
    }
    await input.first().setInputFiles(request.images.map((image) => image.path));
    // Facebook leaves "Post" enabled while images upload, and a post sent then
    // can go out without them: wait for the "Upload progress" bar to go and one
    // large loaded preview per image to appear.
    const uploadedBy = Date.now() + 120000;
    for (;;) {
      const now = await uploadState(dialog);
      if (!now.uploading && now.previews >= request.images.length) break;
      if (Date.now() > uploadedBy) {
        throw new DriverError("page", `The images did not finish uploading within 2 minutes (${now.previews} of ${request.images.length} shown).`);
      }
      await page.waitForTimeout(500);
    }
  }

  const postButton = dialog.getByRole("button", { name: /^post$/i }).first();
  await postButton.waitFor({ state: "visible", timeout: 15000 });
  const enabledBy = Date.now() + 60000;
  while ((await postButton.getAttribute("aria-disabled")) === "true" || (await postButton.isDisabled())) {
    if (Date.now() > enabledBy) throw new DriverError("page", "The Post button stayed disabled.");
    await page.waitForTimeout(1000);
  }

  if (request.dryRun) {
    return { status: "dry-run", groupUrl, screenshot: await screenshot(page, request.screenshotDir, `dry-run-${request.groupId}`) };
  }

  if (request.expiresAt !== undefined && Date.now() >= request.expiresAt) {
    throw new DriverError("page", "Delivery window ended before posting.");
  }
  try {
    await postButton.click();
    await dialog.waitFor({ state: "detached", timeout: 90000 }).catch(async () => {
    await checkSession();
    throw new DriverError("uncertain", "The post box did not close after clicking Post; the post may or may not have gone out.");
    });
    await checkSession();
    const pending = await page.getByText(PENDING_TEXT).first().waitFor({ state: "visible", timeout: 5000 }).then(() => true, () => false);
    return { status: pending ? "pending" : "posted", groupUrl };
  } catch {
    throw new DriverError("uncertain", "The post attempt ended without confirmation; check the group before any manual resend.");
  }
}

function uploadState(dialog) {
  return dialog.evaluate((d) => ({
    uploading: [...d.querySelectorAll('[role="progressbar"]')].some((e) => e.getClientRects().length > 0),
    previews: [...d.querySelectorAll("img")].filter(
      (img) => !img.src.includes("/rsrc.php/") && img.complete && img.naturalWidth > 0 && img.getBoundingClientRect().height >= 80,
    ).length,
  }));
}

async function saveState(context, statePath, userId) {
  // A signed-out state is worth nothing and would overwrite the last good one.
  if (!userId) return;
  const tmp = `${statePath}.tmp-${process.pid}`;
  await context.storageState({ path: tmp });
  await chmod(tmp, 0o600);
  await rename(tmp, statePath);
}

async function screenshot(page, directory, label) {
  if (!directory) return null;
  try {
    await mkdir(directory, { recursive: true, mode: 0o700 });
    const file = path.join(directory, `${new Date().toISOString().replace(/[:.]/g, "-")}-${label.replace(/[^a-z0-9_-]/gi, "_")}.png`);
    await page.screenshot({ path: file });
    return file;
  } catch {
    return null;
  }
}

async function main() {
  let input = "";
  for await (const chunk of process.stdin) {
    input += chunk;
    if (input.length > 256 * 1024) break;
  }
  let answer;
  try {
    answer = { ok: true, result: await run(JSON.parse(input)) };
  } catch (error) {
    answer = error instanceof DriverError
      ? { ok: false, kind: error.kind, error: error.message, screenshot: error.screenshot }
      : { ok: false, kind: error instanceof SyntaxError ? "usage" : "page", error: String(error?.message || error).split("\n")[0], screenshot: null };
  }
  process.stdout.write(`${JSON.stringify(answer)}\n`);
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  await main();
}
