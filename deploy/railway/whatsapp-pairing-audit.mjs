// Observes initial login only. Never interprets protocol payloads or retries sockets.
import { createWhatsAppHealthAudit } from './whatsapp-health-audit.mjs';
import { whatsAppSecurityStatus } from './whatsapp-security.mjs';

export function createWhatsAppPairingAudit({ accountId, attemptId, now = Date.now,
  write = createWhatsAppHealthAudit({ accountId, runId: attemptId }),
  schedule = setTimeout, cancel = clearTimeout } = {}) {
  const startedAt = now();
  let generation = 0, ended = false, timer;
  const observers = new Set();
  function event(stage, extra = {}) {
    if (ended) return;
    try { write({ ...whatsAppSecurityStatus(), adapterVersion: '2026.9.9', event: 'pairing', stage,
      elapsedMs: Math.max(0, now() - startedAt), socketGeneration: generation, ...extra }); } catch {}
  }
  function finish(stage = 'finished') {
    if (ended) return;
    event(stage);
    ended = true;
    cancel(timer);
    for (const detach of observers) detach();
    observers.clear();
  }
  event('started');
  timer = schedule(() => finish('expired'), 180_000);
  timer?.unref?.();
  return {
    event, finish,
    observe(sock, { version, registered = false } = {}) {
      if (ended || !sock?.ev?.on) return;
      // Replacement sockets belong to the same bounded native login attempt.
      for (const detach of observers) detach();
      observers.clear();
      generation++;
      const socketGeneration = generation;
      const socketEvent = (stage, extra = {}) => event(stage, { ...extra, socketGeneration });
      let registrationSeen = registered;
      const seen = new Set();
      const once = (stage, extra) => { if (!seen.has(stage)) { seen.add(stage); socketEvent(stage, extra); } };
      const detach = () => {
        sock.ev.off?.('connection.update', connection);
        sock.ev.off?.('creds.update', credentials);
        observers.delete(detach);
      };
      const credentials = update => {
        if (update?.registered === true && !registrationSeen) {
          registrationSeen = true;
          once('registration_confirmed');
        }
      };
      const connection = update => {
        if (update?.qr) socketEvent('qr_received');
        if (update?.connection === 'connecting') once('connecting');
        if (update?.connection === 'open') once('socket_open');
        if (update?.connection === 'close') {
          const error = update.lastDisconnect?.error;
          const statusCode = error?.output?.statusCode ?? error?.statusCode;
          socketEvent('socket_closed', { statusCode: Number.isInteger(statusCode) ? statusCode : null });
          detach();
        }
      };
      try {
        sock.ev.on('connection.update', connection);
        sock.ev.on('creds.update', credentials);
        observers.add(detach);
        socketEvent('socket_created', { webVersion: Array.isArray(version) ? version.join('.') : null });
        return { event: socketEvent };
      } catch { detach(); }
    },
  };
}
