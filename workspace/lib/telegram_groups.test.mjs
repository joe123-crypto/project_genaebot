import assert from "node:assert/strict";
import test from "node:test";

import {
  CAPTION_LIMIT, DriverError, chatEntry, classify, parseRequest, post, run, whatsappToHtml,
} from "./telegram_groups.mjs";

const ENV = { TELEGRAM_API_ID: "12345", TELEGRAM_API_HASH: "0".repeat(32) };
const rpc = (text, extra = {}) => Object.assign(new Error(text), { text, code: 400, ...extra });

/** Just enough of @mtcute/node for the driver: the client records every call. */
function fakeLib(behaviour = {}) {
  const calls = [];
  class TelegramClient {
    constructor(options) { calls.push(["new", options]); }
    async importSession(session) { calls.push(["importSession", session]); }
    async connect() { calls.push(["connect"]); }
    async destroy() { calls.push(["destroy"]); }
    async exportSession() { return behaviour.exported ?? "exported-session"; }
  }
  for (const name of ["call", "changePrimaryDc", "notifyLoggedIn", "sendCode", "resendCode", "signIn", "checkPassword", "getPasswordHint", "getMe", "logOut", "sendText", "sendMedia", "sendMediaGroup"]) {
    TelegramClient.prototype[name] = async function (...args) {
      calls.push([name, ...args]);
      const answer = behaviour[name];
      if (typeof answer === "function") return answer(...args);
      if (answer instanceof Error) throw answer;
      return answer ?? { id: calls.length };
    };
  }
  TelegramClient.prototype.iterDialogs = async function* () {
    calls.push(["iterDialogs"]);
    for (const dialog of behaviour.dialogs ?? []) yield dialog;
  };
  return {
    calls,
    TelegramClient,
    MemoryStorage: class {},
    Long: { fromString: (value) => ({ long: value }) },
    // thtml keeps whitespace; the fake parses just enough to measure the text.
    thtml: (html) => ({ html, text: html.replace(/<[^>]+>/g, "").replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&") }),
    InputMedia: { photo: (file, params = {}) => ({ photo: file, ...params }) },
  };
}

test("requests are checked before anything connects", () => {
  assert.throws(() => parseRequest({ op: "nope" }), (e) => e.kind === "usage");
  assert.throws(() => parseRequest({ op: "send_code", phone: "0771234567" }), /international/);
  assert.throws(() => parseRequest({ op: "status" }), /session/);
  assert.throws(() => parseRequest({ op: "sign_in", session: "s", phone: "+263771111111", phoneCodeHash: "h", code: "abc" }), /4-8 digits/);
  assert.equal(parseRequest({ op: "sign_in", session: "s", phone: "+263771111111", phoneCodeHash: "h", code: "12 345" }).code, "12345");
  const peer = { type: "channel", id: "1111", accessHash: "-99" };
  assert.throws(() => parseRequest({ op: "post", session: "s", peer: { type: "channel", id: "1" }, text: "x" }), /peer/);
  assert.throws(() => parseRequest({ op: "post", session: "s", peer, text: "x", images: [{ path: "rel.jpg", contentType: "image/jpeg", filename: "a" }] }), /absolute/);
  const ok = parseRequest({ op: "post", session: "s", peer, text: "hi", canSendMedia: false });
  assert.deepEqual([ok.images, ok.canSendMedia], [[], false]);
  assert.equal(ok.canAddWebPagePreviews, true);
  assert.equal(parseRequest({ op: "post", session: "s", peer, text: "hi", canAddWebPagePreviews: false }).canAddWebPagePreviews, false);
});

test("WhatsApp markup becomes Telegram HTML and everything else is escaped", () => {
  assert.deepEqual(whatsappToHtml("*Sale* _now_ ~old~ <b>&"), {
    html: "<b>Sale</b> <i>now</i> <s>old</s> &lt;b&gt;&amp;", plain: "Sale now old <b>&",
  });
  assert.equal(whatsappToHtml("5 * 3 = 15, file_name_v2").html, "5 * 3 = 15, file_name_v2");
  assert.equal(whatsappToHtml("https://x.test/a_b_c").html, "https://x.test/a_b_c");
  assert.equal(whatsappToHtml("```code```").html, "<code>code</code>");
});

test("only chats the account may post in are listed", () => {
  const now = 1_000_000;
  const channel = (extra) => ({ _: "channel", id: 1111, accessHash: { toString: () => "-42" }, title: " Deals ", ...extra });
  const supergroup = chatEntry(channel({ megagroup: true, username: "deals" }), -1001111, now);
  assert.deepEqual(supergroup, { id: "-1001111", name: "Deals", username: "deals", kind: "supergroup",
    peer: { type: "channel", id: "1111", accessHash: "-42" }, canSendMedia: true, canAddWebPagePreviews: true, slowMode: false });
  // Message restrictions still exclude members; preview restrictions do not.
  assert.equal(chatEntry(channel({ megagroup: true, defaultBannedRights: { sendMessages: true, untilDate: 0 } }), -1, now), null);
  assert.equal(chatEntry(channel({ megagroup: true, defaultBannedRights: { sendPlain: true, untilDate: 0 } }), -1, now), null);
  // A personal restriction that has run out no longer counts.
  assert.ok(chatEntry(channel({ megagroup: true, bannedRights: { sendMessages: true, untilDate: now - 5 } }), -1, now));
  assert.equal(chatEntry(channel({ megagroup: true, bannedRights: { sendMessages: true, untilDate: now + 5 } }), -1, now), null);
  // Admins post anyway; pictures can be closed while text is open.
  assert.ok(chatEntry(channel({ megagroup: true, adminRights: {}, defaultBannedRights: { sendMessages: true, untilDate: 0 } }), -1, now));
  assert.equal(chatEntry(channel({ megagroup: true, defaultBannedRights: { sendPhotos: true, untilDate: 0 } }), -1, now).canSendMedia, false);
  // Paid messages would charge the account.
  assert.equal(chatEntry(channel({ megagroup: true, sendPaidMessagesStars: { toString: () => "5" } }), -1, now), null);
  // Broadcast channels: only with the right to post.
  assert.equal(chatEntry(channel({ broadcast: true }), -1, now), null);
  assert.equal(chatEntry(channel({ broadcast: true, adminRights: { postMessages: false } }), -1, now), null);
  assert.equal(chatEntry(channel({ broadcast: true, adminRights: { postMessages: true } }), -1, now).kind, "channel");
  assert.equal(chatEntry(channel({ broadcast: true, creator: true }), -1, now).kind, "channel");
  assert.equal(chatEntry(channel({ megagroup: true, gigagroup: true }), -1, now), null);
  // Left, migrated, forbidden and incomplete chats are out.
  assert.equal(chatEntry(channel({ megagroup: true, left: true }), -1, now), null);
  assert.equal(chatEntry(channel({ megagroup: true, accessHash: undefined }), -1, now), null);
  assert.equal(chatEntry({ _: "chat", id: 5, title: "Old", migratedTo: {} }, -5, now), null);
  assert.equal(chatEntry({ _: "channelForbidden", id: 5 }, -5, now), null);
  assert.equal(chatEntry(channel({ megagroup: true, monoforum: true }), -1, now), null);
  assert.deepEqual(chatEntry({ _: "chat", id: 5, title: "Family" }, -5, now).peer, { type: "chat", id: "5" });
});

test("preview restrictions keep writable groups and respect expiry and admin rights", () => {
  const now = 1_000_000;
  const raw = { _: "channel", id: 1586155328, accessHash: 7n, megagroup: true,
    title: "التجارة الالكترونية | e-commerce Algerien", username: "ecom_dz",
    defaultBannedRights: { embedLinks: true, sendPlain: false, sendPhotos: false, untilDate: 2147483647 } };
  const entry = chatEntry(raw, -1001586155328, now);
  assert.equal(entry.canAddWebPagePreviews, false);
  assert.equal(entry.canSendMedia, true);
  assert.equal(entry.id, "-1001586155328");
  assert.equal(chatEntry({ ...raw, adminRights: {} }, -1, now).canAddWebPagePreviews, true);
  assert.equal(chatEntry({ ...raw, creator: true }, -1, now).canAddWebPagePreviews, true);
  for (const [untilDate, allowed] of [[now - 5, true], [now + 5, false], [0, false]]) {
    const own = { ...raw, defaultBannedRights: {}, bannedRights: { embedLinks: true, untilDate } };
    assert.equal(chatEntry(own, -1, now).canAddWebPagePreviews, allowed);
  }
  assert.equal(chatEntry({ _: "chat", id: 5, title: "Basic", defaultBannedRights: raw.defaultBannedRights }, -5, now).canAddWebPagePreviews, false);
});

test("errors are sorted into what the caller does next", () => {
  assert.equal(classify(rpc("AUTH_KEY_UNREGISTERED", { code: 401 })).kind, "session");
  assert.equal(classify(rpc("PEER_FLOOD")).kind, "blocked");
  const wait = classify(rpc("FLOOD_WAIT_%d", { seconds: 30, code: 420 }));
  assert.deepEqual([wait.kind, wait.seconds], ["blocked", 30]);
  assert.equal(classify(rpc("CHAT_WRITE_FORBIDDEN")).kind, "chat");
  assert.equal(classify(rpc("SLOWMODE_WAIT_%d", { seconds: 60 })).kind, "chat");
  assert.equal(classify(rpc("PHOTO_EXT_INVALID")).kind, "media");
  assert.equal(classify(rpc("CHAT_SEND_PHOTOS_FORBIDDEN")).kind, "media");
  assert.equal(classify(rpc("PHONE_CODE_INVALID")).message, "That code is not right.");
  assert.equal(classify(rpc("API_ID_PUBLISHED_FLOOD")).kind, "usage");
  assert.equal(classify(new Error("socket hang up"), { sending: true }).kind, "uncertain");
  assert.equal(classify(new Error("Cannot read properties of undefined (reading 'messageEmpty')"), { sending: true }).kind, "uncertain");
  assert.equal(classify(new Error("socket hang up")).kind, "usage");
});

test("sign-in: code, then a two-step password when the account has one", async () => {
  const lib = fakeLib({ sendCode: { phoneCodeHash: "h1", length: 5, type: "app", nextType: "sms", timeout: 60 }, signIn: rpc("SESSION_PASSWORD_NEEDED"),
                        getPasswordHint: "pet", checkPassword: { id: 777, firstName: "Shop", username: "shop" } });
  const sent = await run({ op: "send_code", phone: "+263771111111" }, { lib, env: ENV });
  assert.deepEqual(sent, { status: "code_sent", phoneCodeHash: "h1", codeLength: 5, delivery: "app", nextDelivery: "sms",
                           timeout: 60, session: "exported-session" });
  assert.equal(lib.calls[0][1].apiId, 12345);
  const asked = await run({ op: "sign_in", session: "p", phone: "+263771111111", phoneCodeHash: "h1", code: "12345" }, { lib, env: ENV });
  assert.deepEqual(asked, { status: "password_needed", hint: "pet", session: "exported-session" });
  assert.ok(lib.calls.some(([name, session]) => name === "importSession" && session === "p"));
  const done = await run({ op: "password", session: "p2", password: "hunter2" }, { lib, env: ENV });
  assert.deepEqual(done, { status: "signed_in", userId: "777", name: "Shop", username: "shop", session: "exported-session" });
  assert.ok(lib.calls.filter(([name]) => name === "destroy").length >= 3);
});

test("resend_code asks Telegram for the next way, from the pending session", async () => {
  assert.throws(() => parseRequest({ op: "resend_code", session: "p", phone: "+263771111111" }), /phoneCodeHash/);
  const lib = fakeLib({ resendCode: { phoneCodeHash: "h2", length: 5, type: "sms", nextType: "call", timeout: 120 } });
  const sent = await run({ op: "resend_code", session: "p", phone: "+263771111111", phoneCodeHash: "h1" }, { lib, env: ENV });
  assert.deepEqual(sent, { status: "code_sent", phoneCodeHash: "h2", codeLength: 5, delivery: "sms", nextDelivery: "call",
                           timeout: 120, session: "exported-session" });
  assert.ok(lib.calls.some(([name, session]) => name === "importSession" && session === "p"));
  assert.deepEqual(lib.calls.find(([name]) => name === "resendCode")[1], { phone: "+263771111111", phoneCodeHash: "h1" });
  const spent = fakeLib({ resendCode: rpc("SEND_CODE_UNAVAILABLE") });
  await assert.rejects(run({ op: "resend_code", session: "p", phone: "+263771111111", phoneCodeHash: "h1" }, { lib: spent, env: ENV }),
    (e) => e.kind === "login" && /no other way/.test(e.message));
});

test("missing API credentials and refused codes are reported, not thrown raw", async () => {
  await assert.rejects(run({ op: "send_code", phone: "+263771111111" }, { lib: fakeLib(), env: {} }), (e) => e.kind === "usage");
  const lib = fakeLib({ signIn: rpc("PHONE_CODE_EXPIRED") });
  await assert.rejects(run({ op: "sign_in", session: "p", phone: "+263771111111", phoneCodeHash: "h", code: "12345" }, { lib, env: ENV }),
    (e) => e instanceof DriverError && e.kind === "login" && /expired/.test(e.message));
});

test("groups lists dialogs that are postable chats", async () => {
  const dialogs = [
    { peer: { type: "chat", id: -1001111, raw: { _: "channel", id: 1111, megagroup: true, accessHash: 7n, title: "Deals" } } },
    { peer: { type: "chat", id: -1001586155328, raw: { _: "channel", id: 1586155328, megagroup: true,
      accessHash: 9n, title: "التجارة الالكترونية | e-commerce Algerien", defaultBannedRights: { embedLinks: true } } } },
    { peer: { type: "chat", id: -1002222, raw: { _: "channel", id: 2222, broadcast: true, accessHash: 8n, title: "News" } } },
    { peer: { type: "user", id: 99, raw: { _: "user" } } },
  ];
  const result = await run({ op: "groups", session: "s" }, { lib: fakeLib({ dialogs }), env: ENV });
  assert.deepEqual(result.groups.map((g) => [g.id, g.kind, g.canAddWebPagePreviews]),
    [["-1001111", "supergroup", true], ["-1001586155328", "supergroup", false]]);
  assert.equal(result.session, "exported-session");
});

const request = (extra = {}) => parseRequest({ op: "post", session: "s", peer: { type: "channel", id: "1111", accessHash: "-9" },
  text: "*Sale* {link}", images: [], ...extra });
const image = (n) => ({ path: `/pics/${n}.jpg`, contentType: "image/jpeg", filename: `${n}.jpg` });

test("preview-restricted chats keep URLs in text, photo captions and media fallbacks", async () => {
  const url = "https://example.test/sale";
  const text = `*Sale* ${url}`;
  for (const scenario of [
    { name: "text only", options: {} },
    { name: "single picture", options: { images: [image(1)] } },
    { name: "album", options: { images: [image(1), image(2)] }, behaviour: { sendMediaGroup: [{ id: 1 }, { id: 2 }] } },
    { name: "long caption", options: { images: [image(1)], text: `${"x".repeat(CAPTION_LIMIT)} ${url}` } },
    { name: "pictures prohibited", options: { images: [image(1)], canSendMedia: false } },
    { name: "photo rejected", options: { images: [image(1)] }, behaviour: { sendMedia: rpc("PHOTO_EXT_INVALID") } },
    { name: "slow mode", options: { images: [image(1)], slowMode: true, text: `${"x".repeat(CAPTION_LIMIT)} ${url}` } },
  ]) {
    const lib = fakeLib(scenario.behaviour);
    await post(new lib.TelegramClient({}), lib, request({ text, ...scenario.options, canAddWebPagePreviews: false }));
    for (const [name, , message, options] of lib.calls) {
      if (name === "sendText") {
        assert.ok(message.text.includes(url), scenario.name);
        assert.equal(options.disableWebPreview, true, scenario.name);
      } else if (name === "sendMedia" && message.caption) {
        assert.ok(message.caption.text.includes(url), scenario.name);
      } else if (name === "sendMediaGroup") {
        assert.ok(message[0].caption.text.includes(url), scenario.name);
      }
    }
  }
});

test("existing preview behavior is preserved when permission is allowed or absent", async () => {
  for (const options of [{}, { canAddWebPagePreviews: true }, { canAddWebPagePreviews: undefined }]) {
    const lib = fakeLib();
    await post(new lib.TelegramClient({}), lib, request({ text: "https://example.test/sale", ...options }));
    assert.equal(lib.calls.find(([name]) => name === "sendText")[3].disableWebPreview, false);
  }
  const lib = fakeLib();
  const legacy = request({ text: "https://example.test/sale" });
  delete legacy.canAddWebPagePreviews;
  await post(new lib.TelegramClient({}), lib, legacy);
  assert.equal(lib.calls.find(([name]) => name === "sendText")[3].disableWebPreview, false);
});

test("messageEmpty retains available identifiers without confirming or retrying the send", async () => {
  const lib = fakeLib({ sendMediaGroup: [{ id: 31 }, { _: 'messageEmpty', id: 32 }] });
  await assert.rejects(post(new lib.TelegramClient({}), lib, request({ images: [image(1), image(2)] })),
    error => error.kind === 'uncertain' && JSON.stringify(error.messageIds) === '[31,32]');
  assert.equal(lib.calls.filter(([name]) => name === 'sendMediaGroup').length, 1);
});

test("a post with one picture carries its caption; several go as an album", async () => {
  let lib = fakeLib();
  let result = await post(new lib.TelegramClient({}), lib, request({ images: [image(1)] }));
  const media = lib.calls.find(([name]) => name === "sendMedia");
  assert.deepEqual(media[1], { _: "inputPeerChannel", channelId: 1111, accessHash: { long: "-9" } });
  assert.deepEqual(media[2], { photo: "file:/pics/1.jpg", caption: { html: "<b>Sale</b> {link}", text: "Sale {link}" } });
  assert.deepEqual([result.status, result.pictures], ["posted", 1]);

  lib = fakeLib({ sendMediaGroup: [{ id: 1 }, { id: 2 }] });
  result = await post(new lib.TelegramClient({}), lib, request({ images: [image(1), image(2)] }));
  const album = lib.calls.find(([name]) => name === "sendMediaGroup")[2];
  assert.deepEqual(album.map((m) => Boolean(m.caption)), [true, false]);
  assert.deepEqual(result.messageIds, [1, 2]);
});

test("a long caption follows its picture as text; a text-only chat gets the text", async () => {
  let lib = fakeLib();
  await post(new lib.TelegramClient({}), lib, request({ text: "x".repeat(CAPTION_LIMIT + 1), images: [image(1)] }));
  assert.deepEqual(lib.calls.filter(([n]) => n.startsWith("send")).map(([n, , m]) => [n, Boolean(m?.caption)]),
    [["sendMedia", false], ["sendText", false]]);

  lib = fakeLib();
  await post(new lib.TelegramClient({}), lib, request({ images: [image(1)], canSendMedia: false }));
  assert.deepEqual(lib.calls.filter(([n]) => n.startsWith("send")).map(([n]) => n), ["sendText"]);

  lib = fakeLib({ sendMedia: rpc("CHAT_SEND_PHOTOS_FORBIDDEN") });
  const result = await post(new lib.TelegramClient({}), lib, request({ images: [image(1)] }));
  assert.deepEqual([result.status, result.pictures], ["posted", 0]);
  assert.deepEqual(lib.calls.filter(([n]) => n.startsWith("send")).map(([n]) => n), ["sendMedia", "sendText"]);
});

test("a short FLOOD_WAIT is waited out once; a long one or a broken send is never retried", async () => {
  let tries = 0;
  const slept = [];
  let lib = fakeLib({ sendText: () => { if (tries++ === 0) throw rpc("FLOOD_WAIT_%d", { seconds: 20 }); return { id: 5 }; } });
  const result = await post(new lib.TelegramClient({}), lib, request(), { sleep: async (ms) => slept.push(ms) });
  assert.deepEqual([result.status, tries, slept], ["posted", 2, [21_000]]);

  lib = fakeLib({ sendText: rpc("FLOOD_WAIT_%d", { seconds: 3600 }) });
  await assert.rejects(post(new lib.TelegramClient({}), lib, request(), { sleep: async () => assert.fail("no wait") }),
    (e) => e.kind === "blocked");

  lib = fakeLib({ sendText: new Error("connection reset") });
  await assert.rejects(post(new lib.TelegramClient({}), lib, request()), (e) => e.kind === "uncertain");
  assert.equal(lib.calls.filter(([n]) => n === "sendText").length, 1);
});

test("captions keep their lines, and markup is measured as Telegram will count it", async () => {
  const lib = fakeLib();
  await post(new lib.TelegramClient({}), lib, request({ text: "*Sale*\n\nCall   us\nhttps://x.test" }));
  const sent = lib.calls.find(([n]) => n === "sendText")[2];
  assert.equal(sent.text, "Sale\n\nCall   us\nhttps://x.test");
  // 1020 characters inside bold markers: the markers are not counted, so it is a caption.
  const other = fakeLib();
  const plain = await post(new other.TelegramClient({}), other, request({ text: `*${"x".repeat(1020)}*`, images: [image(1)] }));
  assert.equal(plain.pictures, 1);
  await assert.rejects(post(new lib.TelegramClient({}), lib, request({ text: "y".repeat(5000) })), (e) => e.kind === "chat");
});

test("slow mode: a long caption goes as text only, and a short wait is sat out once", async () => {
  let lib = fakeLib();
  const result = await post(new lib.TelegramClient({}), lib, request({ text: "x".repeat(CAPTION_LIMIT + 1), images: [image(1)], slowMode: true }));
  assert.deepEqual(lib.calls.filter(([n]) => n.startsWith("send")).map(([n]) => n), ["sendText"]);
  assert.match(result.note, /Slow mode/);

  let tries = 0;
  const slept = [];
  lib = fakeLib({ sendText: () => { if (tries++ === 0) throw rpc("SLOWMODE_WAIT_%d", { seconds: 10 }); return { id: 6 }; } });
  assert.equal((await post(new lib.TelegramClient({}), lib, request(), { sleep: async (ms) => slept.push(ms) })).status, "posted");
  assert.deepEqual(slept, [11_000]);

  lib = fakeLib({ sendMedia: rpc("PHOTO_EXT_INVALID") });
  const fallback = await post(new lib.TelegramClient({}), lib, request({ images: [image(1)] }));
  assert.deepEqual([fallback.pictures, /refused the picture/.test(fallback.note)], [0, true]);
});


const unsignedQr = () => rpc("AUTH_KEY_UNREGISTERED", { code: 401 });
const qrUser = { id: 777, firstName: "Shop", phoneNumber: "263771111111", raw: { _: "user", id: 777, self: true, phone: "263771111111" } };

test("QR tokens renew from the same session and complete with server-provided identity", async () => {
  const pending = fakeLib({ getMe: unsignedQr(), call: { _: "auth.loginToken", token: Buffer.from("qr-token"), expires: 2000000000 } });
  const started = await run({ op: "qr_start" }, { lib: pending, env: ENV });
  assert.equal(started.url, "tg://login?token=cXItdG9rZW4");
  assert.equal(started.expiresAt, 2000000000000);
  const polled = await run({ op: "qr_poll", session: started.session }, { lib: pending, env: ENV });
  assert.equal(polled.status, "qr_ready");
  assert.ok(pending.calls.some(([name, session]) => name === "importSession" && session === started.session));
  const lib = fakeLib({ call: { _: "auth.loginTokenSuccess", authorization: { _: "auth.authorization", user: qrUser.raw } }, getMe: qrUser });
  const signed = await run({ op: "qr_start" }, { lib, env: ENV });
  assert.equal(signed.userId, "777");
  assert.equal(signed.phone, "+263771111111");
  assert.deepEqual(lib.calls.find(([name]) => name === "notifyLoggedIn"), ["notifyLoggedIn", qrUser.raw]);
});

test("QR migration imports the token on its target DC and preserves a password challenge", async () => {
  let calls = 0;
  const lib = fakeLib({ call: () => ++calls === 1
    ? { _: "auth.loginTokenMigrateTo", dcId: 4, token: Buffer.from("migrate") }
    : { _: "auth.loginTokenSuccess", authorization: { _: "auth.authorization", user: qrUser.raw } },
    getMe: () => { if (!calls) throw unsignedQr(); return qrUser; } });
  assert.equal((await run({ op: "qr_poll", session: "p" }, { lib, env: ENV })).status, "signed_in");
  assert.deepEqual(lib.calls.find(([name]) => name === "changePrimaryDc"), ["changePrimaryDc", 4]);
  assert.deepEqual(lib.calls.filter(([name]) => name === "call")[1][1], { _: "auth.importLoginToken", token: Buffer.from("migrate") });
  const challenge = fakeLib({ getMe: unsignedQr(), call: rpc("SESSION_PASSWORD_NEEDED"), getPasswordHint: "pet" });
  const asked = await run({ op: "qr_poll", session: "p" }, { lib: challenge, env: ENV });
  assert.deepEqual(asked, { status: "password_needed", hint: "pet", session: "exported-session" });
});

test("an already-approved session finishes without exporting a fresh QR token", async () => {
  const lib = fakeLib({ getMe: qrUser });
  const done = await run({ op: "qr_poll", session: "approved-key" }, { lib, env: ENV });
  assert.equal(done.status, "signed_in");
  assert.ok(!lib.calls.some(([name]) => name === "call"));
  assert.deepEqual(lib.calls.find(([name]) => name === "notifyLoggedIn"), ["notifyLoggedIn", qrUser.raw]);
});

test("an import that expires after approval recovers the authorized key", async () => {
  let approved = false;
  const lib = fakeLib({ getMe: () => { if (!approved) throw unsignedQr(); return qrUser; },
    call: (request) => {
      if (request._ === "auth.exportLoginToken") return { _: "auth.loginTokenMigrateTo", dcId: 4, token: Buffer.from("migrate") };
      approved = true;
      throw rpc("AUTH_TOKEN_EXPIRED");
    } });
  const done = await run({ op: "qr_poll", session: "pending-key" }, { lib, env: ENV });
  assert.equal(done.status, "signed_in");
  assert.equal(lib.calls.filter(([name]) => name === "call").length, 2);
  assert.equal(lib.calls.filter(([name]) => name === "changePrimaryDc").length, 1);
});

test("an expired migration renews on the current DC and repeated expiry preserves the key", async () => {
  let calls = 0;
  const lib = fakeLib({ getMe: unsignedQr(), exported: "migrated-session", call: () => {
    calls++;
    if (calls === 1) return { _: "auth.loginTokenMigrateTo", dcId: 4, token: Buffer.from("migrate") };
    if (calls === 2) throw rpc("AUTH_TOKEN_EXPIRED");
    return { _: "auth.loginToken", token: Buffer.from("new"), expires: 2000000000 };
  } });
  const renewed = await run({ op: "qr_poll", session: "pending-key" }, { lib, env: ENV });
  assert.equal(renewed.status, "qr_ready");
  assert.equal(renewed.session, "migrated-session");
  assert.equal(calls, 3);
  const expiring = fakeLib({ getMe: unsignedQr(), call: rpc("AUTH_TOKEN_EXPIRED"), exported: "keep-this-key" });
  assert.deepEqual(await run({ op: "qr_poll", session: "pending-key" }, { lib: expiring, env: ENV }),
    { status: "qr_wait", session: "keep-this-key" });
});

test("a QR identity probe preserves password challenges and does not hide other failures", async () => {
  const challenge = fakeLib({ getMe: rpc("SESSION_PASSWORD_NEEDED"), getPasswordHint: "pet" });
  assert.equal((await run({ op: "qr_poll", session: "p" }, { lib: challenge, env: ENV })).status, "password_needed");
  const failed = fakeLib({ getMe: new Error("network down") });
  await assert.rejects(run({ op: "qr_poll", session: "p" }, { lib: failed, env: ENV }), /network down/);
  assert.ok(!failed.calls.some(([name]) => name === "call"));
});

test('random delivery preserves its deadline and never starts an expired send', async () => {
  const expiresAt = Date.now() - 1;
  const parsed = request({ expiresAt });
  assert.equal(parsed.expiresAt, expiresAt);
  const lib = fakeLib();
  await assert.rejects(post(new lib.TelegramClient({}), lib, parsed), /window ended/);
  assert.equal(lib.calls.filter(([name]) => name === 'sendText').length, 0);
});

test('a Telegram retry cannot wait beyond the random delivery window', async () => {
  const lib = fakeLib({ sendText: rpc('FLOOD_WAIT_%d', { seconds: 20 }) });
  const slept = [];
  await assert.rejects(post(new lib.TelegramClient({}), lib, request({ expiresAt: Date.now() + 1000 }),
    { sleep: async ms => slept.push(ms) }), /window ends before/);
  assert.equal(lib.calls.filter(([name]) => name === 'sendText').length, 1);
  assert.deepEqual(slept, []);
});
