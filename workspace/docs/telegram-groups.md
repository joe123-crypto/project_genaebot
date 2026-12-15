# Telegram group posting

A campaign can post to Telegram chats as well as WhatsApp and Facebook groups. The bot signs in as a
Telegram **user account** through Telegram's own MTProto API, which is free. The library is
[mtcute](https://mtcute.dev), MIT-licensed. The account posts into the groups it is a member of, as
the WhatsApp line does. A Telegram bot account would only reach groups an admin added it to, so the
Bot API does not fit.

Everything here is off unless the bot's service has `GENAIE_TELEGRAM_GROUPS=1`. With the flag off,
a Telegram line or chat in Firestore has no effect: it is never posted to and never listed.

## What the bot needs

| Variable | What it is |
|---|---|
| `GENAIE_TELEGRAM_GROUPS=1` | turns the feature on |
| `TELEGRAM_API_ID`, `TELEGRAM_API_HASH` | the operator's own app credentials from <https://my.telegram.org> → API development tools |

**Use your own `api_id`.** The ids published in open-source examples are flagged by Telegram
(`API_ID_PUBLISHED_FLOOD`).

**Use an account that has been in normal use for a while.** Telegram limits new accounts quickly.
If people report the posts as spam, the account gets `PEER_FLOOD` (it can no longer write to
strangers' chats) or is banned outright.

## The model

**A Telegram account is a line.** It is a `lines` document with a `tg-` id:

```json
lines/tg-shop1 = {"channel": "telegram", "name": "shop1", "telegramUserId": "777…", "phone": "+263…"}
```

The phone is kept as `phone`, never `number`. A line with a `number` is a WhatsApp line everywhere
`promo_membership.account_numbers` is read, and validation refuses a Telegram line that has one.

**A Telegram chat is a group.** It is a `groups` document whose id is the chat's marked id followed
by `@telegram`. A basic group is `-<id>@telegram` and a supergroup or channel is
`-100<id>@telegram`. It uses the same fields as any group (`account`, `promos`, `paused_promos`,
`weekly`, `status`, `name`), and its `source` is `telegram`.

**Which chats are listed.** A refresh walks the account's dialogs and keeps every chat it may post
in:

- **Groups and supergroups:** the account is a member, and neither its own restrictions nor the
  chat's defaults stop it sending messages. A chat that disables link previews stays listed:
  captions retain their URLs, and text sends disable preview cards. The inventory records this
  permission as `canAddWebPagePreviews`; older entries without it keep previews allowed.
  Admins are always in. Supergroups that charge Stars per message are left out.
- **Broadcast channels:** only where the account is the owner or an admin with the right to post.
  Telegram lets no one else publish in a channel. Broadcast groups (gigagroups) are admin-only too.
- **A chat that takes text but not pictures** is listed with `canSendMedia: false`, and its posts
  go out as text.

The roster lists a line's chats when the line has a stored session, its inventory was refreshed in
the last 14 days, and the flag is on. A signed-out line keeps its chats listed but cannot post.

Posting does not depend on that age: a chat's peer and access hash do not expire. Before a line
posts, delivery reads its chats again when the list is over three days old, or when a chat it
must post to is missing from a list over an hour old. So a line that posts keeps its list
current without anyone pressing Refresh. If that read fails, the line posts from the list it
has; if it finds the account signed out, the line stops.

## What is stored where

The session never goes to Firestore. It lives on the volume in `runtime/telegram/<line>/`, a
directory with mode 700 whose files are mode 600.

| File | What it holds |
|---|---|
| `session.json` | the MTProto session string; it *is* the login |
| `pending.json` | a sign-in in progress (method, actor, attempt ID for QR, phone/code hash for code sign-in, session), dropped after 15 min |
| `status.json` | whether the session still works, when it was checked, the last error |
| `groups.json` | the postable chats from the last refresh, with each chat's peer and access hash |
| `ledger.json` | this line's posts today, for its daily limit and the gap between posts |
| `post.lock` | held while the line is posting or being checked |

Each campaign's state directory also keeps `telegram-state.json` (which chats were posted to on which
day) and `telegram-log.jsonl` (one line per attempt).

## Connecting an account (the console API)

Every operation goes through `POST /internal/console/telegram` with the console token and a JSON
body of at most 16 KB. `workspace/bin/console-telegram` handles it.

| `op` | Body | What it does |
|---|---|---|
| `qr_start` | `name`, `actor`, optional `reconnect` | starts QR sign-in; returns `qr_ready`, `url`, `expiresAt`, `attemptId` |
| `qr_poll` | `line`, `actor`, `attemptId` | renews the QR, asks for the password, or authorizes sign-in |
| `qr_cancel` | `line`, `actor`, `attemptId` | cancels only the matching pending QR attempt |
| `login` | `name`, `phone`, `actor` | asks Telegram to send a code (usually to the account's Telegram app); answers `"step": "code_sent"` with `delivery` (where it went), `nextDelivery` (where `resend` would send it, `none` when nowhere) and `timeout` |
| `resend` | `line`, `actor` | sends the pending code the next way Telegram offers (SMS, a call); answers like `login`, and the earlier code stops working |
| `code` | `line`, `code`, `actor` | gives Telegram the code: `"step": "authorized"`, or `"step": "password_needed"` with the account's hint |
| `password` | `line`, `password`, `actor` | gives Telegram the two-step password: `"step": "authorized"`; the password is never stored |
| `finish` | `line`, `actor` | writes the line for an authorized sign-in and stores its session: `"step": "signed_in"`. Never talks to Telegram |
| `lines` | — | every Telegram line: signed in, last check, last error, chat count |
| `check` | `line` | asks Telegram whether the session still works |
| `refresh` | `line` | reads the postable chats and stores them as the line's inventory |
| `groups` | `line` | the stored inventory, each chat marked `saved` if it has settings |
| `remove` | `line` | signs the session out on Telegram, then deletes it and the inventory |

Signing in is two halves. `code` / `password` talk to Telegram and, once it accepts the account,
keep the authorized session in `pending.json`. `finish` writes `lines/tg-<name>` through the same
validated, audited writer as every console edit and stores the session only after that write
succeeds. The console API runs `finish` itself straight after an `authorized` answer, so the
console sees one `signed_in`. If the write fails, the authorized sign-in waits (15 minutes from
the code being sent), and sending the code again retries the write without asking Telegram.

**QR sign-in (default).** The console calls `qr_start` with a name, actor and reconnect intent,
then `qr_poll` with the returned line and attempt ID. The driver exchanges short
`auth.exportLoginToken` requests, imports migration tokens on the target DC, initializes the
logged-in client, and exports its session. The QR URL and expiry go only to the initiating
console; the session stays in private pending storage. Polling preserves the original 15-minute
expiry. Each poll first checks whether the stored key is already authorized. Expiry of a
short-lived QR/import token renews only that token and preserves the current DC/key and original
attempt deadline, including when approval succeeded before an import response expired. `qr_cancel` clears only the actor's matching attempt. QR password and finish requests must
carry the same attempt ID; an old tab cannot change a newer attempt. The account phone and user ID
come from Telegram after approval, rather than from a form. `qr_poll` authorization uses the same
write-bridge `finish` as a code or password. A failed write can be retried by polling again.

**Codes that never arrive.** Telegram can report `delivery: "app"` without a code arriving.
This does not establish why delivery failed. `nextDelivery: "none"` means Telegram offered no
alternate delivery route; in that case use QR sign-in. When another route is provided, the console
can call `resend` after Telegram's timeout. Logs record Telegram's reported route, not proof of
receipt. QR logs contain only the operation, status and outcome, never tokens, sessions or phones.

- Signing in an account that is already connected as another line is refused, and the new session
  is signed out again. Two lines on one account would post twice and split its limits.
- Reconnecting a line signs its previous session out on Telegram (best effort), so old sign-ins do
  not pile up under Settings → Devices.
- Reconnecting a line as a *different* Telegram account deletes the old chat list: access hashes
  belong to one account. Refresh the line to list the new account's chats.

Three bridges keep each kind of request off the others' locks: `lines` and `groups` (reads, 30 s);
the requests that talk to Telegram (sign-in steps, checks, refreshes, 240 s, one at a time);
and `finish`, the only Firestore write, under the config-write lock (60 s). Sign-in steps and
checks give the driver 60 s. The bridges log only `telegram/<op>`.

Telegram tells the account's other devices about the new sign-in, as "Genaie campaigns, server". It
shows in Settings → Devices, where it can also be ended.

Adding a chat to a campaign is the ordinary group write:

```
POST /internal/console/config/groups/-1001234567890%40telegram
     {"fields": {"promos": ["sale"]}, "actor": "joe"}
```

## How a campaign run posts

`run-console-campaign` runs the WhatsApp broadcast unchanged. Each other channel that is switched on
(Facebook, Telegram) runs in its own thread beside it (`console_campaigns.with_side_channels`). The
run's exit status is the worst of them, and a crash in one never stops another.

Each Telegram line posts to one chat at a time:

- Captions, rotation and tracked links are exactly as on WhatsApp. `*bold*`, `_italic_`, `~strike~`
  and code blocks become Telegram formatting.
- One picture goes with its caption. Several go as an album with the caption on the first. A
  caption longer than Telegram's 1024-character limit is sent as a text message straight after the
  pictures. In a slow-mode chat that second message would be refused, so a long caption goes there
  as text only. Captions keep their line breaks (the driver uses mtcute's `thtml`, not `html`,
  which collapses whitespace like a browser).
- A picture Telegram will not take (`PHOTO_EXT_INVALID` and the like) or a chat that takes no
  pictures gets the text alone, with a note in the log.
- Weekly chats are honoured, as on WhatsApp.

The limits:

- A random gap of 60–180 s between two posts from one line, even across campaigns that share it.
  `TELEGRAM_GAP_MIN` and `TELEGRAM_GAP_MAX` change it, with a floor of 30.
- At most 30 posts a line a day (`TELEGRAM_DAILY_POSTS_PER_LINE`).
- One post per chat per campaign per day.
- A send that may have reached Telegram is never repeated. A send Telegram *refused* sent nothing.
  If the refusal was a FLOOD_WAIT or SLOWMODE_WAIT of 60 s or less, the driver waits it out and
  tries once more.

How each outcome is handled:

| Driver answer | Effect |
|---|---|
| `posted` | recorded; the chat is done for today |
| `uncertain` | the connection broke mid-send; recorded as sent and never repeated |
| `chat` | this chat refused (no rights, slow mode, banned, private); the line goes on |
| `session` | Telegram signed the account out; the line is marked signed out and stops |
| `blocked` | `PEER_FLOOD`, or a FLOOD_WAIT over 60 s; the line stops for this run |

`run-console-campaign <slug> --dry-run` prints each line's plan and captions without connecting.

## The driver

`workspace/lib/telegram_groups.mjs` reads one JSON request on stdin and writes one JSON answer on
stdout. Its ops are `send_code`, `resend_code`, `qr_start`, `qr_poll`, `sign_in`, `password`, `status`, `groups`, `post` and `log_out`.
It is handed the session and hands back any refreshed session. `telegram_lines.py` owns the files.

It loads `@mtcute/node` from `GENAIE_TELEGRAM_CLIENT`. The image pins 0.32.9 under
`/usr/local/lib/genaie/telegram`, installed with `--ignore-scripts`. The driver uses mtcute's
in-memory store, so the SQLite module mtcute ships with (better-sqlite3) is never built or loaded.

The tests:

- `workspace/lib/telegram_groups.test.mjs` covers the driver against a fake client: sign-in steps,
  chat rules, captions, the album, the text-only fallback and the flood rules.
- `deploy/railway/telegram-groups.integration.test.mjs` checks, inside the image, that the pinned
  library still has everything the driver calls.

## Not done yet

- **A real sign-in and post.** Only the fakes above have been run.
- **Forum topics.** A post to a forum supergroup goes to its General topic.
