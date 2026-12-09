# Facebook group posting

A campaign can post to Facebook groups as well as WhatsApp groups. Facebook has
no API for this: Meta removed group publishing from the Graph API in v19
(2024). The bot therefore drives a headless Chromium that is signed in as the
account, and clicks through the same composer a person would use. The console
UI for this comes later. Today it works through the console API route and the
`fbg` command in the console repository.

Everything here is off unless the bot's service has `GENAIE_FACEBOOK_GROUPS=1`.
Without that variable, a Facebook line or group in Firestore has no effect on
anything. It is never posted to and never listed as a group, and WhatsApp
behaves exactly as it did before.

## The model

**A Facebook account is a line.** It is a `lines` document with an `fb-` id:

```json
lines/fb-shop1 = {"channel": "facebook", "name": "shop1", "facebookUserId": "1000…", "rank": 3}
```

A WhatsApp line has no `channel` (or `"whatsapp"`) and keeps its `number`. A
workspace can have any number of Facebook lines. Validation keeps the two kinds
apart:

- A Facebook line has no number.
- A Facebook group must be on a Facebook line, and a WhatsApp group must not be.

**A Facebook group is a group.** It is a `groups` document whose id is the
Facebook group id or vanity name followed by `@facebook`, for example
`1176243220831822@facebook` or `harare.cars@facebook`. It uses the same fields
as a WhatsApp group (`account`, `promos`, `paused_promos`, `weekly`, `status`,
`name`), so a campaign's groups can be any mix of the two. Its `source` is
`facebook`.

**Presence comes from the volume.** A WhatsApp group appears in the roster
because WhatsApp discovery saw it. A Facebook group appears because the line's
group inventory lists it. The roster lists a Facebook line's groups only when
all three of these hold:

- the line has a stored session;
- its inventory was refreshed in the last 14 days;
- the flag is on.

A signed-out line keeps its groups listed but cannot post (`canPost: false`).
Saved settings for a group the inventory no longer lists stay in Firestore,
exactly like a WhatsApp group the bot has left.

## What is stored where

The browser session never goes to Firestore. It lives on the bot's volume, in
`runtime/facebook/<line>/`. The directory is mode 700 and every file in it is
mode 600.

| File | What it holds |
|---|---|
| `state.json` | the Playwright storage state: only facebook.com and fbcdn.net cookies |
| `status.json` | whether the session still works, when it was checked, the last error |
| `groups.json` | the joined groups from the last refresh, with the time of that refresh |
| `ledger.json` | this line's posts today, for its daily limit and the gap between posts |
| `post.lock` | held while a browser is open for this line |
| `screenshots/` | a screenshot from each failed post |

Each campaign's state directory also keeps two files:

- `facebook-state.json` records which groups were posted to on which day.
- `facebook-log.jsonl` has one line per attempt.

## Connecting an account

Facebook signs in through a real browser on the operator's own machine. From
the console repository:

```sh
fbg connect --account shop1            # a visible browser; sign in, then close it
fbg push --account shop1 --workspace <workspace id>
```

`push` exports the profile's storage state and sends it to the bot as
`POST /internal/console/facebook {"op": "session", "name": "shop1", "storageState": …}`.
The bot then does three things:

1. It checks that the session is signed in (it holds a `c_user` cookie).
2. It writes `lines/fb-shop1` through the same validated and audited writer as
   every console edit.
3. Only after that write succeeds, it stores the session.

Pushing again replaces the session. This is how a signed-out line is
reconnected.

**The known risk.** The session was created on the operator's machine and is
then used from Railway's data centre, in another country. Facebook may notice
the change and ask for a security check. When it does, the next check or post
gets the error kind `session`, and the line is marked signed out. The fix is to
run `fbg connect` (pass the check in the browser) and then `fbg push` again.
Using the account normally from the operator's own machine as well makes these
checks less likely.

## The console API

All Facebook operations go through one route:
`POST /internal/console/facebook`. It needs the console token and a JSON body
of at most 544 KB. `workspace/bin/console-facebook` handles the request, and
its answer has the same shape as `console-write`'s.

| `op` | Body | What it does |
|---|---|---|
| `session` | `name`, `storageState`, `actor` | creates or updates the line and stores its session |
| `lines` | — | every Facebook line: signed in, last check, last error, group count |
| `check` | `line` | opens Facebook with the session and records whether it still works |
| `refresh` | `line` | reads the joined groups and stores them as the line's inventory |
| `groups` | `line` | the stored inventory, each group marked `saved` if it has settings |
| `remove` | `line` | deletes the session and inventory; the line stops at once |

`check` and `refresh` open a browser. If the line already has one open (a
campaign posting, or another check), the request gets 409 rather than a second
browser.

Adding a group to campaigns uses the ordinary config write:

```
POST /internal/console/config/groups/111%40facebook
     {"fields": {"promos": ["sale"]}, "actor": "joe"}
```

`account` may be left out, and the line that joined the group posts to it. If
it is given, it must be a Facebook line. Saved settings take effect only while
the group is in a line's inventory, as a WhatsApp group's settings take effect
only while the bot is a member.

## How a campaign run posts

`run-console-campaign` still runs the WhatsApp broadcast unchanged. When the
flag is on and the campaign has Facebook groups that can post, it runs the
Facebook posts in a thread beside the broadcast. One scheduled run therefore
covers both channels, and the deploy gate's run-duration rules apply to both.
The run's exit status is the worse of the two. A crash on the Facebook side is
reported and never stops the WhatsApp side.

Each line runs in its own thread and posts to one group at a time. Each post
opens a fresh browser that holds the line's lock until it closes. Posting follows these rules:

- It follows the campaign's captions, rotation and tracked links exactly as on
  WhatsApp. WhatsApp's `*bold*`, `_italic_` and `~strike~` markers are removed,
  because Facebook would show them literally.
- It uses the same pictures, already downloaded for the WhatsApp side.
- It honours weekly groups: a group set to Mondays is posted to only on Mondays.

These limits make the posting behave like a careful person:

- There is a random gap of 120–240 seconds between two posts from one line.
  `FACEBOOK_GAP_MIN` and `FACEBOOK_GAP_MAX` change it, with a minimum of 60.
  The gap holds even across two campaigns that share a line.
- A line makes at most 10 posts a day (`FACEBOOK_DAILY_POSTS_PER_LINE`).
- A group gets one post per campaign per day, however many schedule entries
  the campaign has.
- **Nothing is retried.** A post whose outcome is unclear (the composer did not
  close) counts as sent, so a group is never posted to twice by mistake.

How each outcome is handled:

| Driver answer | Effect |
|---|---|
| `posted` | recorded; the group is done for today |
| `pending` | the group holds posts for admin approval; recorded as sent |
| `uncertain` | the post may exist; recorded as sent and never repeated |
| `page` | this group failed (no post box, say); the line goes on |
| `session` | the line is marked signed out and stops |
| `blocked` | Facebook limited the account; the line stops for this run |

The run's timeout grows to cover the slowest line: its group count times
(maximum gap + 90 s).

`run-console-campaign <slug> --dry-run` prints each line's plan and captions
without opening a browser.

## The driver

`workspace/lib/facebook_groups.mjs` reads one JSON request on stdin and writes
one JSON answer on stdout. Its operations are `status`, `groups` and `post`.
It loads `playwright-core` from `GENAIE_PLAYWRIGHT_CORE`. The image pins
`playwright-core` 1.65.1 under `/usr/local/lib/genaie/playwright` and installs
the headless Chromium build that version is tested with in `/opt/ms-playwright`.

The driver finds Facebook's controls by their English labels ("Write
something…", "Photo/video", "Post"). Two things follow from that:

- The account's Facebook language must be English.
- A change to Facebook's page can break it. When that happens, posts fail with
  kind `page` and a screenshot in `screenshots/`.

When pictures are attached, the driver waits for their upload to finish before
it clicks Post. Facebook enables Post during the upload.

`deploy/railway/facebook-groups.integration.test.mjs` drives the real browser
against a local fake Facebook (`deploy/railway/fixtures/fake-facebook.mjs`).

## Not done yet

- The console UI: lines, group picking, sign-in status.
- Facebook Pages and profile posts.
- Signing in on the server, for accounts with two-factor prompts.
- A real post has not yet been made with the bot's driver. Only a dry run
  in a real group has been run, from the laptop tool.
