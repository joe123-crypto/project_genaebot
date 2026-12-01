// WhatsApp refuses a retired web client during setup (status 403/405), and Baileys'
// fetchLatestBaileysVersion() reads its own repository constant rather than WhatsApp,
// so it goes stale between Baileys releases. Resolve the live client revision and keep
// the upstream lookup as the fallback.
const SOURCE = 'https://web.whatsapp.com/sw.js';
const HEADERS = { 'sec-fetch-site': 'none',
  'user-agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36' };
const REVISION = /\\?"client_revision\\?":\s*(\d+)/;
const TTL_MS = 6 * 3_600_000;
const RETRY_MS = 60_000;
const TIMEOUT_MS = 10_000;

export function createWhatsAppWebVersionResolver({ fetchImpl = fetch, now = Date.now, ttlMs = TTL_MS,
  retryMs = RETRY_MS, timeoutMs = TIMEOUT_MS, warn = console.warn } = {}) {
  let cached = null;
  return async function resolveWhatsAppWebVersion(fallback) {
    if (cached && now() < cached.until) {
      return cached.version ? { version: cached.version } : await fallback();
    }
    try {
      const response = await fetchImpl(SOURCE, { headers: HEADERS, signal: AbortSignal.timeout(timeoutMs) });
      if (!response.ok) throw new Error(`status ${response.status}`);
      const revision = Number(REVISION.exec(await response.text())?.[1]);
      // A truncated or reshaped sw.js must not pin the socket to a bogus revision.
      if (!Number.isSafeInteger(revision) || revision <= 0) throw new Error('no client revision');
      const version = [2, 3000, revision];
      cached = { version, until: now() + ttlMs };
      return { version };
    } catch (error) {
      // Hold the failure briefly: a refused handshake retries a dozen times.
      cached = { version: null, until: now() + retryMs };
      warn(`[whatsapp-version] live WhatsApp Web revision unavailable (${error.message}); using the bundled version.`);
      return await fallback();
    }
  };
}
