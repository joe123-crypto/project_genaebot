// Talks to Telegram as a user account (MTProto), for one operation per run.
//
//   node telegram_groups.mjs < request.json > result.json
//
// Request: {"op": "send_code", "phone": "+263..."}
//          {"op": "resend_code", "session": "...", "phone": "...", "phoneCodeHash": "..."}
//                                                    (sends the code the next way Telegram offers)
//          {"op": "sign_in", "session": "...", "phone": "...", "phoneCodeHash": "...", "code": "12345"}
//          {"op": "password", "session": "...", "password": "..."}
//          {"op": "status", "session": "..."}
//          {"op": "log_out", "session": "..."}            (ends the session on Telegram too)
//          {"op": "groups", "session": "...", "limit": 2000}
//          {"op": "post", "session": "...", "peer": {"type": "channel" | "chat", "id": "123", "accessHash": "456"},
//           "text": "...", "images": [{"path", "contentType", "filename"}], "canSendMedia": true,
//           "canAddWebPagePreviews": true, "slowMode": false}
// Result:  {"ok": true, "result": {...}}         ("session" in it is to be stored)
//       or {"ok": false, "kind": "login" | "session" | "blocked" | "chat" | "uncertain" | "usage", "error": "..."}
//
// "login" means a sign-in step was refused (a wrong or expired code, a wrong
// password); "session" means the stored session no longer signs in; "blocked"
// means Telegram limited the account (PEER_FLOOD, or a long FLOOD_WAIT);
// "chat" means this one chat refused the post; "uncertain" means the send was
// interrupted after it started, so the message may exist. Nothing here retries
// a send that may have reached Telegram. A send Telegram refused with a short
// FLOOD_WAIT or SLOWMODE_WAIT is retried once after the wait, since a refusal
// sent nothing.
//
// The session is a string (mtcute's exportSession) that this file is given and
// hands back; telegram_lines.py owns where it is stored. A session is the login
// itself, so it is never logged.
//
// The library is @mtcute/node, loaded from GENAIE_TELEGRAM_CLIENT (the image
// installs it outside the volume); this file has no other dependency. It runs
// with an in-memory store, so mtcute's native SQLite module is never loaded.
// TELEGRAM_API_ID and TELEGRAM_API_HASH come from the environment.

import path from "node:path";
import { pathToFileURL } from "node:url";

const DEFAULT_CLIENT = "/usr/local/lib/genaie/telegram/node_modules/@mtcute/node/index.js";
const OPS = ["send_code", "resend_code", "qr_start", "qr_poll", "sign_in", "password", "status", "groups", "post", "log_out"];
const IMAGE_TYPES = new Set(["image/jpeg", "image/png", "image/webp"]);
// Telegram's limit for a caption on a picture (4096 for a text message).
export const CAPTION_LIMIT = 1024;
export const TEXT_LIMIT = 4096;
// A refused send waits out a FLOOD_WAIT this short and tries once more; longer
// means the account is being limited, and the line stops for the run.
export const FLOOD_RETRY_SECONDS = 60;
const PHONE = /^\+[1-9][0-9]{6,14}$/;
const PEER_ID = /^[0-9]{1,20}$/;
const HASH = /^-?[0-9]{1,20}$/;

export class DriverError extends Error {
  constructor(kind, message, extra = {}) {
    super(message);
    this.kind = kind;
    Object.assign(this, extra);
  }
}

/** Checks a request's shape; throws DriverError("usage") when it is wrong. */
export function parseRequest(request) {
  const usage = (message) => new DriverError("usage", message);
  if (!request || typeof request !== "object" || Array.isArray(request)) throw usage("The request must be an object.");
  const { op } = request;
  if (!OPS.includes(op)) throw usage(`op must be one of ${OPS.join(", ")}.`);
  const parsed = { op };
  const session = () => {
    if (typeof request.session !== "string" || !request.session || request.session.length > 8192) throw usage("session is required.");
    parsed.session = request.session;
  };
  if (op === "qr_start") {
    // QR sign-in has no phone number until Telegram identifies the account.
  } else if (op === "send_code") {
    if (typeof request.phone !== "string" || !PHONE.test(request.phone)) throw usage("phone must be in international format, +<country code><number>.");
    parsed.phone = request.phone;
  } else if (op === "sign_in" || op === "resend_code") {
    session();
    if (typeof request.phone !== "string" || !PHONE.test(request.phone)) throw usage("phone is required.");
    if (typeof request.phoneCodeHash !== "string" || !request.phoneCodeHash || request.phoneCodeHash.length > 200) throw usage("phoneCodeHash is required.");
    if (op === "resend_code") {
      Object.assign(parsed, { phone: request.phone, phoneCodeHash: request.phoneCodeHash });
      return parsed;
    }
    if (typeof request.code !== "string" || !/^[0-9]{4,8}$/.test(request.code.replace(/[\s-]/g, ""))) throw usage("The code is 4-8 digits.");
    Object.assign(parsed, { phone: request.phone, phoneCodeHash: request.phoneCodeHash, code: request.code.replace(/[\s-]/g, "") });
  } else if (op === "password") {
    session();
    if (typeof request.password !== "string" || !request.password || request.password.length > 256) throw usage("password is required.");
    parsed.password = request.password;
  } else {
    session();
  }
  if (op === "groups") {
    const limit = request.limit ?? 2000;
    if (!Number.isInteger(limit) || limit < 1 || limit > 5000) throw usage("limit must be 1-5000.");
    parsed.limit = limit;
  }
  if (op === "post") {
    const peer = request.peer;
    if (!peer || !["channel", "chat"].includes(peer.type) || typeof peer.id !== "string" || !PEER_ID.test(peer.id)
        || (peer.type === "channel" && (typeof peer.accessHash !== "string" || !HASH.test(peer.accessHash)))) {
      throw usage("peer must be {type: channel|chat, id, accessHash for a channel}.");
    }
    if (typeof request.text !== "string" || !request.text.trim() || request.text.length > 60000) throw usage("text is required.");
    const images = request.images ?? [];
    if (!Array.isArray(images) || images.length > 10) throw usage("images must be a list of at most 10.");
    for (const image of images) {
      if (!image || typeof image.path !== "string" || !path.isAbsolute(image.path) || !IMAGE_TYPES.has(image.contentType)
          || typeof image.filename !== "string" || !image.filename) {
        throw usage("Each image needs an absolute path, a JPEG, PNG or WebP contentType and a filename.");
      }
    }
    Object.assign(parsed, { peer, text: request.text, images, canSendMedia: request.canSendMedia !== false,
                            canAddWebPagePreviews: request.canAddWebPagePreviews !== false,
                            slowMode: request.slowMode === true });
  }
  if (request.expiresAt !== undefined) {
    if (!Number.isFinite(request.expiresAt) || request.expiresAt <= 0) throw usage("expiresAt must be a timestamp in milliseconds.");
    parsed.expiresAt = request.expiresAt;
  }
  return parsed;
}

const escapeHtml = (text) => text.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");

/**
 * WhatsApp's inline styling as Telegram HTML: *bold*, _italic_, ~strike~ and
 * ```mono```. Everything else is escaped. A marker counts only when it wraps a
 * run of text on one line with no space just inside it, so "5 * 3" and
 * "file_name_v2" are left alone -- the same rule facebook_delivery uses to strip
 * them. Returns {html, plain}. The HTML is for mtcute's thtml, which keeps
 * newlines and spaces as written; the limits are measured on what it parses.
 */
export function whatsappToHtml(text) {
  const tags = { "*": "b", _: "i", "~": "s" };
  let html = escapeHtml(text).replace(/```([^`]+?)```/g, "<code>$1</code>");
  let plain = text.replace(/```([^`]+?)```/g, "$1");
  for (const [mark, tag] of Object.entries(tags)) {
    const q = mark.replace(/[*~]/g, "\\$&");
    const pattern = new RegExp(`(?<![\\w${q}])${q}(?=\\S)([^${q}\\n]*?\\S)${q}(?![\\w${q}])`, "g");
    html = html.replace(pattern, `<${tag}>$1</${tag}>`);
    plain = plain.replace(pattern, "$1");
  }
  return { html, plain };
}

function banned(rights, field, nowSeconds) {
  if (!rights || !rights[field]) return false;
  const until = rights.untilDate ?? 0;
  return until === 0 || until > nowSeconds;
}

/**
 * One dialog's chat as an inventory entry, or null when the account cannot post
 * there. A group or supergroup is in when the account may send messages;
 * link-preview restrictions do not prohibit URLs. A broadcast channel (and a
 * broadcast group) only when the account administers it with the right to post,
 * which is all Telegram allows.
 */
export function chatEntry(raw, markedId, nowSeconds = Math.floor(Date.now() / 1000)) {
  // A monoforum is a channel's direct-message inbox, which charges per message.
  if (!raw || raw.left || raw.min || raw.monoforum) return null;
  const own = raw.bannedRights;
  const defaults = raw.defaultBannedRights;
  const admin = Boolean(raw.creator || raw.adminRights);
  const refuses = (field) => banned(own, field, nowSeconds) || banned(defaults, field, nowSeconds);
  const memberCanPost = !refuses("viewMessages") && !refuses("sendMessages") && !refuses("sendPlain");
  const memberCanSendMedia = !refuses("sendMedia") && !refuses("sendPhotos");
  let kind;
  let allowed;
  let peer;
  if (raw._ === "channel") {
    if (raw.accessHash == null) return null;
    peer = { type: "channel", id: String(raw.id), accessHash: raw.accessHash.toString() };
    if (raw.broadcast) {
      kind = "channel";
      allowed = Boolean(raw.creator || raw.adminRights?.postMessages);
    } else if (raw.gigagroup) {
      kind = "broadcast-group";
      allowed = admin;
    } else if (raw.megagroup) {
      kind = "supergroup";
      // Paid messages would charge the account Stars for every post.
      const paid = raw.sendPaidMessagesStars != null && Number(raw.sendPaidMessagesStars.toString()) > 0;
      allowed = admin || (memberCanPost && !paid);
    } else {
      return null;
    }
  } else if (raw._ === "chat") {
    if (raw.deactivated || raw.migratedTo) return null;
    kind = "group";
    peer = { type: "chat", id: String(raw.id) };
    allowed = admin || memberCanPost;
  } else {
    return null;
  }
  if (!allowed) return null;
  return {
    id: String(markedId),
    name: String(raw.title || "").trim().slice(0, 200) || null,
    username: raw.username || null,
    kind,
    peer,
    canSendMedia: kind === "channel" || admin || memberCanSendMedia,
    canAddWebPagePreviews: kind === "channel" || admin || !refuses("embedLinks"),
    slowMode: !admin && Boolean(raw.slowmodeEnabled),
  };
}

/** The kind of failure an error from mtcute (or the network) is. */
export function classify(error, { sending = false } = {}) {
  const text = typeof error?.text === "string" ? error.text : "";
  const code = typeof error?.code === "number" ? error.code : null;
  const message = text || String(error?.message || error).split("\n")[0];
  if (sending && /messageEmpty/i.test(message)) {
    return new DriverError("uncertain", "Telegram returned an empty message response after sending. Delivery is uncertain; check the chat before any manual resend.");
  }
  if (!text) {
    // Not an answer from Telegram: the connection broke, or the library failed.
    // A send that broke may have arrived.
    return new DriverError(sending ? "uncertain" : "usage", `Telegram could not be reached: ${message}`);
  }
  if (/^(AUTH_KEY_UNREGISTERED|AUTH_KEY_INVALID|AUTH_KEY_DUPLICATED|SESSION_REVOKED|SESSION_EXPIRED|USER_DEACTIVATED|USER_DEACTIVATED_BAN)$/.test(text) || code === 401) {
    return new DriverError("session", `Telegram signed this account out (${text}). Connect it again.`);
  }
  if (/^(PHONE_CODE_INVALID|PHONE_CODE_EXPIRED|PHONE_CODE_EMPTY|PASSWORD_HASH_INVALID|PHONE_NUMBER_INVALID|PHONE_NUMBER_BANNED|PHONE_NUMBER_FLOOD|PHONE_NUMBER_UNOCCUPIED|PHONE_PASSWORD_FLOOD|SEND_CODE_UNAVAILABLE|PHONE_CODE_HASH_EMPTY)$/.test(text)) {
    const words = {
      PHONE_CODE_INVALID: "That code is not right.",
      PHONE_CODE_EXPIRED: "That code has expired. Start again to get a new one.",
      PHONE_CODE_EMPTY: "Enter the code Telegram sent.",
      PASSWORD_HASH_INVALID: "That two-step verification password is not right.",
      PHONE_NUMBER_INVALID: "Telegram does not recognise that phone number.",
      PHONE_NUMBER_BANNED: "Telegram has banned that phone number.",
      PHONE_NUMBER_FLOOD: "Telegram has had too many sign-in attempts for this number. Try again later.",
      PHONE_CODE_HASH_EMPTY: "That sign-in has expired. Start again.",
      PHONE_NUMBER_UNOCCUPIED: "That phone number has no Telegram account.",
      PHONE_PASSWORD_FLOOD: "Too many password attempts. Try again later.",
      SEND_CODE_UNAVAILABLE: "Telegram has no other way left to send the code. Start again later.",
    };
    return new DriverError("login", words[text] || text);
  }
  if (/^API_ID_(INVALID|PUBLISHED_FLOOD)$/.test(text)) {
    return new DriverError("usage", `The bot's TELEGRAM_API_ID/TELEGRAM_API_HASH were refused (${text}).`);
  }
  if (text.startsWith("FLOOD_WAIT") || text.startsWith("FLOOD_PREMIUM_WAIT")) {
    const seconds = Number(error.seconds ?? text.match(/(\d+)$/)?.[1] ?? 0);
    return new DriverError("blocked", `Telegram asked this account to wait ${seconds} s (FLOOD_WAIT).`, { seconds });
  }
  if (/^(PEER_FLOOD|USER_RESTRICTED|FROZEN_METHOD_INVALID|FROZEN_PARTICIPANT_MISSING)$/.test(text)) {
    return new DriverError("blocked", `Telegram is limiting this account (${text}).`);
  }
  if (/^CHAT_SEND_(PHOTOS|MEDIA)_FORBIDDEN$/.test(text)) {
    return new DriverError("media", `This chat does not take pictures (${text}).`);
  }
  if (/^(PHOTO_EXT_INVALID|PHOTO_INVALID_DIMENSIONS|PHOTO_SAVE_FILE_INVALID|PHOTO_INVALID|IMAGE_PROCESS_FAILED|PHOTO_CROP_SIZE_SMALL)$/.test(text)) {
    // Telegram would not take the picture itself; the words can still go.
    return new DriverError("media", `Telegram refused the picture (${text}).`);
  }
  if (text.startsWith("SLOWMODE_WAIT")) {
    const seconds = Number(error.seconds ?? text.match(/(\d+)$/)?.[1] ?? 0);
    return new DriverError("chat", `The chat is in slow mode for another ${seconds} s (SLOWMODE_WAIT).`, { seconds, slowMode: true });
  }
  // Anything else Telegram answered is a refusal by, or about, this one chat:
  // CHAT_WRITE_FORBIDDEN, USER_BANNED_IN_CHANNEL, CHANNEL_PRIVATE,
  // SLOWMODE_WAIT_X, CHAT_ADMIN_REQUIRED, ALLOW_PAYMENT_REQUIRED, ...
  // A refusal means nothing was sent.
  return new DriverError("chat", `The chat refused the post (${text}).`);
}

export async function loadClientLibrary(env = process.env) {
  const target = env.GENAIE_TELEGRAM_CLIENT || DEFAULT_CLIENT;
  return import(pathToFileURL(target).href);
}

function apiCredentials(env) {
  const apiId = Number(env.TELEGRAM_API_ID);
  const apiHash = env.TELEGRAM_API_HASH || "";
  if (!Number.isInteger(apiId) || apiId <= 0 || !/^[0-9a-f]{32}$/i.test(apiHash)) {
    throw new DriverError("usage", "TELEGRAM_API_ID and TELEGRAM_API_HASH are not set on the bot (register them at my.telegram.org).");
  }
  return { apiId, apiHash };
}

/** A connected client, from a stored session or (for send_code) a fresh one. */
export async function openClient(lib, env, session = null) {
  const client = new lib.TelegramClient({
    ...apiCredentials(env),
    storage: new lib.MemoryStorage(),
    logLevel: 0,
    disableUpdates: true,
    initConnectionOptions: { deviceModel: "Genaie campaigns", appVersion: "1.0", systemVersion: "server" },
  });
  if (session) await client.importSession(session, true);
  await client.connect();
  return client;
}

/**
 * What a sent code says: where it went ("app", "sms", "call", "email",
 * "email_required", ...), where a resend would send it ("none" when there is
 * no other way), and how many seconds Telegram wants before a resend.
 */
async function codeSent(client, sent) {
  if (!sent?.phoneCodeHash) throw new DriverError("login", "Telegram did not send a code for that number.");
  return { status: "code_sent", phoneCodeHash: sent.phoneCodeHash, codeLength: sent.length || null,
           delivery: sent.type ?? null, nextDelivery: sent.nextType ?? null, timeout: sent.timeout || null,
           session: await client.exportSession() };
}

/** A poll can resume after Telegram authorized the key but before we saved the result. */
async function qrIdentity(client) {
  try { return await client.getMe(); }
  catch (error) {
    if (error?.text === "AUTH_KEY_UNREGISTERED") return null;
    throw error;
  }
}

async function qrSignedIn(client, user) {
  // Match mtcute's own QR flow: initialize from the verified raw user, not
  // auth.authorization (which resets network sessions with disableUpdates).
  await client.notifyLoggedIn(user.raw);
  return { status: "signed_in", ...describeUser(user), phone: user.phoneNumber ? `+${user.phoneNumber.replace(/^\+/, "")}` : null,
    session: await client.exportSession() };
}

/** Bounded QR exchanges. A short-lived token expiring never discards the auth key. */
async function qrStep(client, env, poll = false) {
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      if (poll || attempt > 0) {
        const user = await qrIdentity(client);
        if (user) return await qrSignedIn(client, user);
      }
      const { apiId, apiHash } = apiCredentials(env);
      let answer = await client.call({ _: "auth.exportLoginToken", apiId, apiHash, exceptIds: [] });
      if (answer._ === "auth.loginTokenMigrateTo") {
        await client.changePrimaryDc(answer.dcId);
        answer = await client.call({ _: "auth.importLoginToken", token: answer.token });
      }
      if (answer._ === "auth.loginToken") {
        return { status: "qr_ready", url: `tg://login?token=${Buffer.from(answer.token).toString("base64url")}`,
          expiresAt: answer.expires * 1000, session: await client.exportSession() };
      }
      if (answer._ !== "auth.loginTokenSuccess") throw new DriverError("usage", "Telegram returned an invalid QR sign-in response.");
      return await qrSignedIn(client, await client.getMe());
    } catch (error) {
      if (error?.text === "SESSION_PASSWORD_NEEDED") {
        let hint = null;
        try { hint = await client.getPasswordHint(); } catch { /* optional */ }
        return { status: "password_needed", hint, session: await client.exportSession() };
      }
      if (error?.text === "AUTH_TOKEN_EXPIRED") {
        // The import may already have authorized this key. Re-probe before
        // renewing, and always export the current DC/key for the next poll.
        if (attempt === 0) continue;
        return { status: "qr_wait", session: await client.exportSession() };
      }
      throw error;
    }
  }
}

function describeUser(user) {
  return {
    userId: String(user.id),
    name: [user.firstName, user.lastName].filter(Boolean).join(" ") || null,
    username: user.username || null,
  };
}

function inputPeer(lib, peer) {
  return peer.type === "channel"
    ? { _: "inputPeerChannel", channelId: Number(peer.id), accessHash: lib.Long.fromString(peer.accessHash) }
    : { _: "inputPeerChat", chatId: Number(peer.id) };
}

/**
 * Sends one campaign post. Pictures go as one message (an album for several),
 * the caption on it when it fits Telegram's caption limit, otherwise as a text
 * message straight after. A chat that refuses pictures gets the text alone.
 */
export async function post(client, lib, request, { sleep = (ms) => new Promise((r) => setTimeout(r, ms)) } = {}) {
  const peer = inputPeer(lib, request.peer);
  // thtml, not html: html collapses newlines and runs of spaces like a browser.
  const text = lib.thtml(whatsappToHtml(request.text).html);
  const length = text.text.length;
  // Too long for any one message: this chat fails, the line goes on (another
  // chat may get a shorter caption variant).
  if (length > TEXT_LIMIT) throw new DriverError("chat", `The caption is ${length} characters; Telegram allows ${TEXT_LIMIT}.`);
  const captioned = length <= CAPTION_LIMIT;
  let images = request.canSendMedia ? request.images : [];
  let skipped = null;
  if (images.length && !captioned && request.slowMode) {
    // Slow mode refuses the caption's message right after the picture, which
    // would leave a picture without its words or link. Words alone are better.
    images = [];
    skipped = "Slow mode: the caption is too long to go on a picture, so it went as text only.";
  }

  // Each step is one Telegram request. A refusal (an RpcError) sent nothing; a
  // short FLOOD_WAIT is waited out once. Anything that is not a refusal may
  // have been delivered, and is never repeated.
  const attempt = async (send) => {
    for (let tries = 0; ; tries++) {
      try {
        if (request.expiresAt !== undefined && Date.now() >= request.expiresAt) {
          throw new DriverError("chat", "Delivery window ended before sending.");
        }
        const result = await send();
        const messages = Array.isArray(result) ? result : [result];
        if (!messages.length || messages.some(message => !message || message._ === "messageEmpty" || !Number.isSafeInteger(message.id) || message.id <= 0)) {
          throw new DriverError("uncertain", "Telegram returned messageEmpty or no confirmed message identifier; check the chat before any manual resend.",
            { messageIds: messages.filter(message => Number.isSafeInteger(message?.id) && message.id > 0).map(message => message.id) });
        }
        return result;
      } catch (error) {
        const failure = error instanceof DriverError ? error : classify(error, { sending: true });
        const waits = failure.kind === "blocked" || failure.slowMode;
        if (waits && failure.seconds && failure.seconds <= FLOOD_RETRY_SECONDS && tries === 0) {
          if (request.expiresAt !== undefined && Date.now() + (failure.seconds + 1) * 1000 >= request.expiresAt) {
            throw new DriverError("chat", "Delivery window ends before Telegram's retry is allowed.");
          }
          await sleep((failure.seconds + 1) * 1000);
          continue;
        }
        throw failure;
      }
    }
  };

  const sendText = () => attempt(() => client.sendText(peer, text, {
    disableWebPreview: request.canAddWebPagePreviews === false || images.length > 0,
  }));
  if (!images.length) {
    const message = await sendText();
    return { status: "posted", messageIds: [message.id], pictures: 0, ...(skipped ? { note: skipped } : {}) };
  }
  const media = images.map((image, index) => lib.InputMedia.photo(`file:${image.path}`,
    index === 0 && captioned ? { caption: text } : {}));
  let messages;
  try {
    messages = images.length === 1
      ? [await attempt(() => client.sendMedia(peer, media[0]))]
      : await attempt(() => client.sendMediaGroup(peer, media));
  } catch (error) {
    if (error.kind !== "media") throw error;
    // Pictures refused, so nothing went out: send the words on their own.
    const message = await sendText();
    return { status: "posted", messageIds: [message.id], pictures: 0, note: error.message };
  }
  const ids = messages.map((m) => m.id);
  if (captioned) return { status: "posted", messageIds: ids, pictures: images.length };
  try {
    const message = await sendText();
    return { status: "posted", messageIds: [...ids, message.id], pictures: images.length };
  } catch (error) {
    // The pictures are up already; repeating them would post twice.
    return { status: "posted", messageIds: ids, pictures: images.length, note: `The caption did not follow: ${error.message}` };
  }
}

export async function run(request, { lib, env = process.env, sleep } = {}) {
  const parsed = parseRequest(request);
  lib = lib || (await loadClientLibrary(env));
  let client;
  try {
    if (parsed.op === "qr_start") {
      client = await openClient(lib, env);
      return await qrStep(client, env);
    }
    if (parsed.op === "send_code") {
      client = await openClient(lib, env);
      return await codeSent(client, await client.sendCode({ phone: parsed.phone }));
    }
    client = await openClient(lib, env, parsed.session);
    if (parsed.op === "qr_poll") return await qrStep(client, env, true);
    if (parsed.op === "resend_code") {
      return await codeSent(client, await client.resendCode({ phone: parsed.phone, phoneCodeHash: parsed.phoneCodeHash }));
    }
    if (parsed.op === "sign_in" || parsed.op === "password") {
      let user;
      try {
        user = parsed.op === "sign_in"
          ? await client.signIn({ phone: parsed.phone, phoneCodeHash: parsed.phoneCodeHash, phoneCode: parsed.code })
          : await client.checkPassword(parsed.password);
      } catch (error) {
        if (error?.text === "SESSION_PASSWORD_NEEDED") {
          let hint = null;
          try { hint = await client.getPasswordHint(); } catch { /* the hint is a courtesy */ }
          return { status: "password_needed", hint: hint || null, session: await client.exportSession() };
        }
        throw error;
      }
      return { status: "signed_in", ...describeUser(user),
        ...(user.phoneNumber ? { phone: `+${user.phoneNumber.replace(/^\+/, "")}` } : {}), session: await client.exportSession() };
    }
    if (parsed.op === "status") {
      return { status: "signed_in", ...describeUser(await client.getMe()) };
    }
    if (parsed.op === "log_out") {
      await client.logOut();
      return { status: "logged_out" };
    }
    if (parsed.op === "groups") {
      const now = Math.floor(Date.now() / 1000);
      const groups = [];
      let seen = 0;
      for await (const dialog of client.iterDialogs({ archived: "keep" })) {
        if (++seen > 20000 || groups.length >= parsed.limit) break;
        const chat = dialog.peer;
        if (!chat || chat.type !== "chat") continue;
        const entry = chatEntry(chat.raw, chat.id, now);
        if (entry) groups.push(entry);
      }
      return { groups, session: await client.exportSession() };
    }
    return await post(client, lib, parsed, sleep ? { sleep } : {});
  } catch (error) {
    if (error instanceof DriverError) throw error;
    throw classify(error, { sending: parsed.op === "post" });
  } finally {
    try { await client?.destroy(); } catch { /* closing is best effort */ }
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
      ? { ok: false, kind: error.kind === "media" ? "chat" : error.kind, error: error.message,
          ...(Array.isArray(error.messageIds) ? { messageIds: error.messageIds } : {}) }
      : { ok: false, kind: "usage", error: String(error?.message || error).split("\n")[0] };
  }
  process.stdout.write(`${JSON.stringify(answer)}\n`);
  // mtcute can keep timers alive after destroy(); the answer is written.
  process.exit(0);
}

if (process.argv[1] && import.meta.url === pathToFileURL(path.resolve(process.argv[1])).href) {
  await main();
}
