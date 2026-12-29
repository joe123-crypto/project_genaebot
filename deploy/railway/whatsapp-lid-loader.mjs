// Load-time compatibility patch: covers installed packages and OpenClaw's
// integrity-checked plugin captures without changing vendor files on disk.
import { registerHooks } from 'node:module';
import { readFileSync } from 'node:fs';
import { createWhatsAppTransportResolver, rejectUnverifiedBaileysLoad } from './whatsapp-transport.mjs';
import { noteVerifiedWhatsAppTransport } from './whatsapp-security.mjs';

export const SUPPORTED_WHATSAPP_VERSION = '2026.9.9';
const checkedPackages = new Set();
const HELPER = new URL('./whatsapp-lid-recovery.mjs', import.meta.url).href;
const CACHE_HELPER = new URL('./whatsapp-cache-cleanup.mjs', import.meta.url).href;
const HEALTH_HELPER = new URL('./whatsapp-health-audit.mjs', import.meta.url).href;
const DISCOVERY_HELPER = new URL('./whatsapp-group-discovery.mjs', import.meta.url).href;
const ACTIVITY_HELPER = new URL('./whatsapp-group-activity.mjs', import.meta.url).href;
const ACTIONS_HELPER = new URL('./whatsapp-group-actions.mjs', import.meta.url).href;
const TAKEOVER_HELPER = new URL('./whatsapp-human-takeover.mjs', import.meta.url).href;
const WEB_VERSION_HELPER = new URL('./whatsapp-web-version.mjs', import.meta.url).href;
const SECURITY_HELPER = new URL('./whatsapp-security.mjs', import.meta.url).href;
const RECOVERY_HELPER = new URL('./whatsapp-recovery.mjs', import.meta.url).href;
const PAIRING_HELPER = new URL('./whatsapp-pairing-audit.mjs', import.meta.url).href;
const CACHE_MARKER = '// GENAIE_WHATSAPP_EXPIRED_CACHE_CLEANUP_V1';
const CACHE_START = '\t\tif (started || closed) return;\n\t\tstarted = true;\n\t\tconst listen = (event, listener) => {';
const FROM = 'const from = group ? remoteJid : await socketSession.resolveInboundJid(remoteJid);';
const SENDER = 'const senderE164 = group ? participantJid ? await socketSession.resolveInboundJid(participantJid) : null : from;';
const PHONE_NORMALIZER = 'function normalizeWhatsAppIngressPhone(value) {\n\tconst trimmed = value.trim();\n\tif (!trimmed) return null;\n\treturn normalizeE164(trimmed);\n}';
const MARKER = '// GENAIE_WHATSAPP_LID_RECOVERY_V1';

export function patchWhatsAppGroupDiscovery(source) {
  const marker = '// GENAIE_WHATSAPP_GROUP_DISCOVERY_V1';
  if (source.includes(marker)) return source;
  const changes = [
    ['\tconst controller = new WhatsAppConnectionController({',
      '\tconst genaieGroupDiscovery = genaieCreateWhatsAppGroupDiscovery({ accountId: account.accountId });\n', false],
    ['\t\t\tstatusController.noteConnected();',
      '\n\t\t\tgenaieGroupDiscovery.start(controller.getCurrentSock());', true],
    ['\t\t\tconst reason = await controller.waitForClose().finally(() => {',
      '\n\t\t\t\tgenaieGroupDiscovery.stop();', true],
    ['\t\tstatusController.markStopped();',
      '\t\tgenaieGroupDiscovery.stop();\n', false],
  ];
  for (const [anchor] of changes) {
    if (source.split(anchor).length !== 2) throw new Error('WhatsApp group discovery contract changed; review adapter before upgrading');
  }
  for (const [anchor, addition, after] of changes) source = source.replace(anchor, after ? anchor + addition : addition + anchor);
  return `${marker}\nimport { createWhatsAppGroupDiscovery as genaieCreateWhatsAppGroupDiscovery } from ${JSON.stringify(DISCOVERY_HELPER)};\n` + source;
}

export function patchWhatsAppDecryptionAudit(source) {
  const marker = '// GENAIE_WHATSAPP_DECRYPTION_AUDIT_V1';
  if (source.includes(marker)) return source;
  const changes = [
    ['\tconst controller = new WhatsAppConnectionController({', '\tconst genaieDecryption = genaieCreateDecryptionAudit({ accountId: account.accountId });\n', false],
    ['\t\t\t\t\tcreateListener: async ({ sock, connection: connectionLocal }) => {', '\n\t\t\t\t\t\tgenaieDecryption.start(sock);', true],
    ['\t\t\tconst reason = await controller.waitForClose().finally(() => {', '\n\t\t\t\tgenaieDecryption.stop();', true],
    ['\t\tstatusController.markStopped();', '\t\tgenaieDecryption.stop();\n', false],
  ];
  for (const [anchor] of changes) if (source.split(anchor).length !== 2) throw new Error('WhatsApp decryption observer contract changed');
  for (const [anchor, addition, after] of changes) source = source.replace(anchor, after ? anchor + addition : addition + anchor);
  return marker + '\nimport { createDecryptionAudit as genaieCreateDecryptionAudit } from ' +
    JSON.stringify(new URL('./whatsapp-decryption-audit.mjs', import.meta.url).href) + ';\n' + source;
}

export function patchWhatsAppGroupActivity(source) {
  const marker = '// GENAIE_WHATSAPP_GROUP_ACTIVITY_V1';
  if (source.includes(marker)) return source;
  const changes = [
    ['\tconst controller = new WhatsAppConnectionController({',
      '\tconst genaieGroupActivity = genaieCreateWhatsAppGroupActivity({ accountId: account.accountId });\n', false],
    ['\t\t\t\t\tcreateListener: async ({ sock, connection: connectionLocal }) => {',
      '\n\t\t\t\t\t\tgenaieGroupActivity.start(sock);', true],
    ['\t\t\tconst reason = await controller.waitForClose().finally(() => {',
      '\n\t\t\t\tgenaieGroupActivity.stop();', true],
    ['\t\tstatusController.markStopped();', '\t\tgenaieGroupActivity.stop();\n', false],
  ];
  for (const [anchor] of changes) {
    if (source.split(anchor).length !== 2) throw new Error('WhatsApp activity contract changed; review adapter before upgrading');
  }
  for (const [anchor, addition, after] of changes) source = source.replace(anchor, after ? anchor + addition : addition + anchor);
  return `${marker}\nimport { createWhatsAppGroupActivity as genaieCreateWhatsAppGroupActivity } from ${JSON.stringify(ACTIVITY_HELPER)};\n` + source;
}

export function patchWhatsAppGroupActions(source) {
  const marker = '// GENAIE_WHATSAPP_GROUP_ACTIONS_V1';
  if (source.includes(marker)) return source;
  const changes = [
    ['\tconst controller = new WhatsAppConnectionController({',
      '\tconst genaieGroupActions = genaieCreateWhatsAppGroupActions({ accountId: account.accountId, canJoin: () => { const channel = loadCurrentMonitorConfig()?.channels?.whatsapp; const accounts = channel?.accounts ?? {}; const configured = Object.hasOwn(accounts, account.accountId) || account.accountId === "default" && (Object.keys(accounts).length === 0 || Boolean(channel?.authDir)); return Boolean(channel) && configured && channel.enabled !== false && accounts[account.accountId]?.enabled !== false; } });\n', false],
    ['\t\t\tstatusController.noteConnected();',
      '\n\t\t\tgenaieGroupActions.start(controller.getCurrentSock());', true],
    ['\t\t\tconst reason = await controller.waitForClose().finally(() => {',
      '\n\t\t\t\tgenaieGroupActions.stop();', true],
    ['\t\tstatusController.markStopped();',
      '\t\tgenaieGroupActions.stop();\n', false],
  ];
  for (const [anchor] of changes) {
    if (source.split(anchor).length !== 2) throw new Error('WhatsApp group actions contract changed; review adapter before upgrading');
  }
  for (const [anchor, addition, after] of changes) source = source.replace(anchor, after ? anchor + addition : addition + anchor);
  return `${marker}\nimport { createWhatsAppGroupActions as genaieCreateWhatsAppGroupActions } from ${JSON.stringify(ACTIONS_HELPER)};\n` + source;
}

// Inbound access control drops a DM the operator typed by hand (it is fromMe,
// and the chat is not the operator's self-chat) without telling anyone. Record
// the peer first, so the public-service-gate plugin can stop replying there. By
// this point the adapter has already dropped the echoes of the bot's own sends
// and every receipt, reaction and deletion, so what reaches here is a person.
export function patchWhatsAppHumanTakeover(source) {
  const marker = '// GENAIE_WHATSAPP_HUMAN_TAKEOVER_V1';
  if (source.includes(marker)) return source;
  const guard = '\t\tif (params.isFromMe && (policy.account.selfChatMode === false || !policy.isSamePhone(params.from))) {';
  const anchor = '\t\t\tlogWhatsAppVerbose$2(params.verbose, "Skipping outbound DM (fromMe); no pairing reply needed.");\n\t\t\treturn blockedInboundAccess(policy);';
  for (const contract of [guard, anchor]) {
    if (source.split(contract).length !== 2) throw new Error('WhatsApp human takeover contract changed; review adapter before upgrading');
  }
  // The echo filter and the user-content filter are what make this branch mean
  // "a person typed this". Without them in front of it, it means nothing.
  for (const ordering of ['if (shouldSkipRecentOutboundEcho(msg)) return null;', 'if (!hasInboundUserContent(msg.message ?? void 0)) return null;']) {
    if (source.split(ordering).length !== 2) throw new Error('WhatsApp outbound echo filtering contract changed; review adapter before upgrading');
  }
  const addition = '\n\t\t\tgenaieNoteHumanTakeover({ accountId: params.accountId, from: params.from, remoteJid: params.remoteJid, group: params.group, selfE164: params.selfE164, messageTimestampMs: params.messageTimestampMs, connectedAtMs: params.connectedAtMs });';
  const replacement = anchor.replace('\n\t\t\treturn blockedInboundAccess(policy);', addition + '\n\t\t\treturn blockedInboundAccess(policy);');
  return `${marker}\nimport { noteHumanTakeover as genaieNoteHumanTakeover } from ${JSON.stringify(TAKEOVER_HELPER)};\n` + source.replace(anchor, () => replacement);
}

export function patchWhatsAppHealthAudit(source) {
  const marker = '// GENAIE_WHATSAPP_HEALTH_AUDIT_V1';
  if (source.includes(marker)) return source;
  const changes = [
    ['\tconst controller = new WhatsAppConnectionController({',
      '\tconst genaieAudit = genaieCreateWhatsAppHealthAudit({ accountId: account.accountId, runId });\n'],
    ['\t\t\tconst connectionId = newConnectionId();\n\t\t\tconst shouldDebounce',
      '\t\t\tgenaieAudit({ event: "connect_attempt", connectionId });\n', true],
    ['\t\t\t\t\t\tconst watchdogReason = transportSilentMs > transportTimeoutMs ? "transport-inactive" : "app-silent";',
      '\n\t\t\t\t\t\tgenaieAudit({ event: "watchdog", connectionId: snapshot.connectionId, reason: watchdogReason });', true],
    ['\t\t\t\tif (setupDecision) {',
      '\n\t\t\t\t\tgenaieAudit({ event: "setup_failure", connectionId, statusCode: setupDecision.normalized.statusCode, reason: setupDecision.healthState });', true],
    ['\t\t\tstatusController.noteConnected();',
      '\n\t\t\tgenaieAudit({ event: "connected", connectionId, reason: "connected" });', true],
    ['\t\t\tstatusController.noteReconnectAttempts(controller.getReconnectAttempts());',
      '\t\t\tgenaieAudit({ event: "disconnected", connectionId, statusCode: decision.normalized.statusCode, reason: decision.healthState });\n'],
    ['\t\tstatusController.markStopped();',
      '\t\tgenaieAudit({ event: "stopped", reason: stopRequested() || sigintStop ? "shutdown" : "stopped", planned: stopRequested() || sigintStop });\n'],
  ];
  for (const [anchor, addition, after] of changes) {
    if (source.split(anchor).length !== 2) throw new Error('WhatsApp lifecycle audit contract changed; review adapter before upgrading');
    // The connection ID anchor spans the next declaration; insert between them.
    const replacement = anchor.includes('const shouldDebounce')
      ? anchor.replace('\n\t\t\tconst shouldDebounce', '\n' + addition + '\t\t\tconst shouldDebounce')
      : after ? anchor + addition : addition + anchor;
    source = source.replace(anchor, replacement);
  }
  return `${marker}\nimport { createWhatsAppHealthAudit as genaieCreateWhatsAppHealthAudit } from ${JSON.stringify(HEALTH_HELPER)};\n` + source;
}

// Keep operational hints aligned with credential-preserving terminal policy.
export function patchWhatsAppRecoveryHints(source) {
  const marker = '// GENAIE_WHATSAPP_RECOVERY_HINTS_V1';
  if (source.includes(marker)) return source;
  const replacements = [
    ['else if (setupDecision.healthState === "conflict") runtime.error(',
      'else if (setupDecision.healthState === "conflict") runtime.error("WhatsApp session conflict. Preserve credentials, resolve competing owners, then explicitly retry this account.");'],
    ['else runtime.error(`WhatsApp Web connection closed during setup',
      'else runtime.error("WhatsApp recovery stopped during setup. Review this account’s compatibility, restriction or storage status before retrying. Saved credentials retained.");'],
    ['runtime.error(`WhatsApp Web connection closed (status ${decision.normalized.statusLabel}: session conflict)',
      'runtime.error("WhatsApp session conflict. Preserve credentials, resolve competing owners, then explicitly retry this account.");'],
  ];
  for (const [anchor, replacement] of replacements) {
    const lines = source.split('\n');
    const matches = lines.map((line, index) => line.includes(anchor) ? index : -1).filter(index => index >= 0);
    if (matches.length !== 1) throw new Error('WhatsApp recovery hint contract changed; review adapter before upgrading');
    const index = matches[0], indentation = /^\s*/.exec(lines[index])[0];
    lines[index] = indentation + replacement;
    source = lines.join('\n');
  }
  return marker + '\n' + source;
}

export function patchWhatsAppLoginHints(source) {
  const marker = '// GENAIE_WHATSAPP_LOGIN_HINTS_V1';
  if (source.includes(marker)) return source;
  const anchor = 'throw new Error("Session logged out; cache cleared. Re-run login.", { cause: result.error });';
  const lines = source.split('\n');
  const notices = lines.map((line, index) => line.includes('WhatsApp reported the session is logged out. Cleared cached web session;') ? index : -1).filter(index => index >= 0);
  if (notices.length !== 1 || source.split(anchor).length !== 2) throw new Error('WhatsApp login diagnostic contract changed');
  const index = notices[0];
  lines[index] = /^\s*/.exec(lines[index])[0] + 'runtime.error(danger("WhatsApp authentication requires operator-assisted linking. Saved credentials are preserved; use the affected account’s explicit relink control."));';
  return marker + '\n' + lines.join('\n').replace(anchor,
    'throw new Error("Session logged out; saved credentials preserved. Operator-assisted linking required.", { cause: result.error });');
}

export function patchWhatsAppCacheCleanup(source) {
  if (source.includes(CACHE_MARKER)) return source;
  for (const contract of [
    'function createWhatsAppGroupMetadataCacheOwner(params)',
    'const localCache = /* @__PURE__ */ new Map();',
    'if (entry.expiresAt <= Date.now())',
    'expires <= now',
    'for (const detach of detachListeners.splice(0)) detach();',
  ]) {
    if (!source.includes(contract)) throw new Error('WhatsApp cache cleanup contract changed; review before enabling');
  }
  if (source.split(CACHE_START).length !== 2) throw new Error('WhatsApp cache cleanup owner start changed; review before enabling');
  const replacement = CACHE_START.replace('\t\tconst listen', `\t\tdetachListeners.push(genaieStartExpiredCacheCleanup([\n\t\t\t[localCache, "expires"],\n\t\t\t[reconnectCache, "expires"],\n\t\t\t[params.baileysCache, "expiresAt"]\n\t\t]));\n\t\tconst listen`);
  return `${CACHE_MARKER}\nimport { startExpiredWhatsAppCacheCleanup as genaieStartExpiredCacheCleanup } from ${JSON.stringify(CACHE_HELPER)};\n` + source.replace(CACHE_START, replacement);
}

export function patchWhatsAppMonitor(source) {
  if (source.includes(MARKER)) return source;
  if (!source.includes('function createWhatsAppInboundMessageNormalizer(')) throw new Error('WhatsApp LID compatibility patch no longer matches upstream; review before upgrading OpenClaw');
  for (const anchor of [FROM, SENDER, PHONE_NORMALIZER]) {
    if (source.split(anchor).length !== 2) throw new Error('WhatsApp LID compatibility patch no longer matches upstream; review before upgrading OpenClaw');
  }
  return `${MARKER}\nimport { resolveWhatsAppSender as genaieResolveWhatsAppSender } from ${JSON.stringify(HELPER)};\n` + source
    .replace(PHONE_NORMALIZER, PHONE_NORMALIZER.replace('return normalizeE164(trimmed);', 'const lid = /^(\\d+)(?::\\d+)?@(lid|hosted\\.lid)$/.exec(trimmed);\n\tif (lid) return `${lid[1]}@${lid[2]}`;\n\treturn normalizeE164(trimmed);'))
    .replace(FROM, 'const from = group ? remoteJid : await genaieResolveWhatsAppSender(msg, { resolveInboundJid: socketSession.resolveInboundJid, cfg: options.loadConfig?.() ?? options.cfg, accountId: options.accountId });')
    .replace(SENDER, 'const senderE164 = group ? participantJid ? await socketSession.resolveInboundJid(participantJid) : null : from?.includes("@") ? null : from;');
}

export function patchWhatsAppIdentity(source) {
  if (source.includes(MARKER)) return source;
  const anchor = 'function getSenderIdentity(msg, authDir) {';
  if (source.split(anchor).length !== 2) throw new Error('WhatsApp LID identity patch no longer matches upstream; review before upgrading OpenClaw');
  return `${MARKER}\n` + source.replace(anchor, anchor + `
\tconst conversation = msg.admission?.conversation;
\tif (conversation?.kind === "direct" && /^\\d+@(lid|hosted\\.lid)$/.test(conversation.id)) {
\t\treturn { jid: null, lid: conversation.id, e164: null, name: msg.platform.senderName ?? msg.platform.sender?.name ?? null };
\t}
`);
}

export function patchWhatsAppTargets(source) {
  if (source.includes(MARKER)) return source;
  const anchor = 'function normalizeWhatsAppTarget(value) {\n\tconst candidate = stripWhatsAppTargetPrefixes(value);';
  if (source.split(anchor).length !== 2) throw new Error('WhatsApp LID target patch no longer matches upstream; review before upgrading OpenClaw');
  return `${MARKER}\n` + source.replace(anchor, anchor + `
\tconst opaque = /^(\\d{1,32})(?::\\d+)?@(lid|hosted\\.lid)$/i.exec(candidate);
\tif (opaque) return \`\${opaque[1]}@\${opaque[2].toLowerCase()}\`;
`);
}

export function patchWhatsAppWebVersion(source) {
  const marker = '// GENAIE_WHATSAPP_WEB_VERSION_V1';
  if (source.includes(marker)) return source;
  const anchor = 'const { version } = await fetchLatestBaileysVersion();';
  if (source.split(anchor).length !== 2) throw new Error('WhatsApp web version contract changed; review adapter before upgrading');
  return `${marker}\nimport { createWhatsAppWebVersionResolver as genaieCreateWhatsAppWebVersionResolver } from ${JSON.stringify(WEB_VERSION_HELPER)};\nconst genaieResolveWhatsAppWebVersion = genaieCreateWhatsAppWebVersionResolver();\n` + source
    .replace(anchor, 'const { version } = await genaieResolveWhatsAppWebVersion(fetchLatestBaileysVersion, { authDir, maxAgeMs: typeof opts.onQr === "function" ? 30_000 : undefined });');
}

export function patchWhatsAppSocketSecurity(source) {
  const marker = '// GENAIE_WHATSAPP_SOCKET_SECURITY_V1';
  if (source.includes(marker)) return source;
  const start = 'const sock = makeWASocket({';
  const end = '\t\t...opts.cachedGroupMetadata ? { cachedGroupMetadata: opts.cachedGroupMetadata } : {}\n\t});';
  if (!source.includes('function createWaSocketInternal(') || source.split(start).length !== 2 || source.split(end).length !== 2) {
    throw new Error('WhatsApp security configuration error: socket contract changed; refusing an unprotected socket');
  }
  return `${marker}\nimport { secureWhatsAppSocketOptions as genaieSecureWhatsAppSocketOptions } from ${JSON.stringify(SECURITY_HELPER)};\n` + source
    .replace(start, 'const sock = makeWASocket(genaieSecureWhatsAppSocketOptions({')
    .replace(end, end.replace('\n\t});', '\n\t}));'));
}

export function patchWhatsAppPairingSockets(source) {
  const marker = '// GENAIE_WHATSAPP_PAIRING_SOCKET_AUDIT_V1';
  if (source.includes(marker)) return source;
  const changes = [
    ['\tconst saveCreds = async () => {', '\tlet genaiePairingSocketAudit;\n\tconst saveCreds = async () => {'],
    ['\t\tawait writeCredsJsonAtomically(authDir, state.creds);',
      '\t\ttry {\n\t\t\tawait writeCredsJsonAtomically(authDir, state.creds);\n\t\t\tif (state.creds.registered) genaiePairingSocketAudit?.event("credentials_persisted");\n\t\t} catch (error) {\n\t\t\tgenaiePairingSocketAudit?.event("persistence_failed");\n\t\t\tthrow error;\n\t\t}'],
    ['\tsocketRef.current = sock;',
      '\tgenaiePairingSocketAudit = opts.genaiePairingAudit?.observe(sock, { version, registered: state.creds.registered === true });\n\tsocketRef.current = sock;'],
  ];
  for (const [anchor] of changes) if (source.split(anchor).length !== 2) throw new Error('WhatsApp pairing socket audit contract changed');
  for (const [anchor, replacement] of changes) source = source.replace(anchor, () => replacement);
  return marker + '\n' + source;
}

export function patchWhatsAppPairingLogin(source) {
  const marker = '// GENAIE_WHATSAPP_PAIRING_LOGIN_AUDIT_V1';
  if (source.includes(marker)) return source;
  const changes = [
    ['\t\tactiveLogins.delete(accountId);', '\t\tlogin.genaiePairingAudit?.finish();\n\t\tactiveLogins.delete(accountId);'],
    ['\t\tsocketTiming: login.socketTiming,', '\t\tsocketTiming: login.socketTiming,\n\t\tgenaiePairingAudit: login.genaiePairingAudit,'],
    ['\t\t\t\tcurrent.sock = sock;', '\t\t\t\tlogin.genaiePairingAudit?.event("socket_replaced");\n\t\t\t\tcurrent.sock = sock;'],
    ['\t\tif (result.outcome === "connected") {', '\t\tif (result.outcome === "connected") {\n\t\t\tlogin.genaiePairingAudit?.event("login_confirmed");'],
    ['\t\tcurrent.error = result.message;', '\t\tlogin.genaiePairingAudit?.event("failed", { statusCode: result.statusCode });\n\t\tcurrent.error = result.message;'],
    ['\t\tcurrent.error = err instanceof Error ? err.message : String(err);', '\t\tlogin.genaiePairingAudit?.event("failed");\n\t\tcurrent.error = err instanceof Error ? err.message : String(err);'],
    ['\tconst loginId = randomUUID();', '\tconst loginId = randomUUID();\n\tconst genaiePairingAudit = genaieCreateWhatsAppPairingAudit({ accountId: account.accountId, attemptId: loginId });'],
    ['\t\tsock = await createWaSocket(false, Boolean(opts.verbose), {', '\t\tsock = await createWaSocket(false, Boolean(opts.verbose), {\n\t\t\tgenaiePairingAudit,'],
    ['\t\tid: loginId,', '\t\tid: loginId,\n\t\tgenaiePairingAudit,'],
    ['\t\tclearTimeout(qrTimer);\n\t\tawait resetActiveLogin(account.accountId);', '\t\tclearTimeout(qrTimer);\n\t\tgenaiePairingAudit.finish("failed");\n\t\tawait resetActiveLogin(account.accountId);'],
    ['\t\tclearTimeout(qrTimer);\n\t\tcloseWaSocket(sock);', '\t\tclearTimeout(qrTimer);\n\t\tgenaiePairingAudit.finish("failed");\n\t\tcloseWaSocket(sock);'],
  ];
  for (const [anchor] of changes) if (source.split(anchor).length !== 2) throw new Error('WhatsApp QR login audit contract changed');
  for (const [anchor, replacement] of changes) source = source.replace(anchor, () => replacement);
  return marker + '\nimport { createWhatsAppPairingAudit as genaieCreateWhatsAppPairingAudit } from ' + JSON.stringify(PAIRING_HELPER) + ';\n' + source;
}

export function patchWhatsAppPairingController(source) {
  const marker = '// GENAIE_WHATSAPP_PAIRING_REPLACEMENT_AUDIT_V1';
  if (source.includes(marker)) return source;
  const anchor = '\t\t\t\t...params.socketTiming,\n\t\t\t\tonQr: params.onQr,';
  if (source.split(anchor).length !== 2) throw new Error('WhatsApp replacement socket audit contract changed');
  return marker + '\n' + source.replace(anchor, anchor.replace('\n\t\t\t\tonQr:', '\n\t\t\t\tgenaiePairingAudit: params.genaiePairingAudit,\n\t\t\t\tonQr:'));
}

export function patchWhatsAppConnectionRecovery(source) {
  const marker = '// GENAIE_WHATSAPP_CONNECTION_RECOVERY_V1';
  if (source.includes(marker)) return source;
  const replace = (anchor, replacement) => {
    if (source.split(anchor).length !== 2) throw new Error('WhatsApp recovery contract changed; review adapter before upgrading');
    source = source.replace(anchor, () => replacement);
  };
  const method = (start, end, replacement) => {
    const first = source.indexOf(start), last = source.indexOf(end, first + start.length);
    if (first < 0 || last < 0 || source.indexOf(start, first + 1) >= 0) throw new Error('WhatsApp recovery method contract changed');
    source = source.slice(0, first) + replacement + source.slice(last);
  };
  replace('\t\tthis.authDir = params.authDir;', '\t\tthis.authDir = params.authDir;\n\t\tthis.genaieRecovery = genaieCreateWhatsAppRecovery({ accountId: this.accountId, authDir: this.authDir, refreshVersion: genaieRefreshWhatsAppWebVersion, audit: genaieCreateRecoveryAudit({ accountId: this.accountId }) });');
  replace('\tasync openConnectionOwned(params) {\n\t\tawait this.ensureConnectionOwnership();', '\tasync openConnectionOwned(params) {\n\t\tawait this.ensureConnectionOwnership();\n\t\tawait this.genaieRecovery.beforeOpen({ sleep: this.sleep, signal: this.abortSignal });');
  replace('\t\t\t\tauthDir: this.authDir,', '\t\t\t\tauthDir: this.authDir,\n\t\t\t\tgenaieAccountId: this.accountId,');
  replace('\t\t\tconnection.unregisterTransportActivity = this.attachTransportActivityListener(sock);', '\t\t\tconnection.unregisterTransportActivity = this.attachTransportActivityListener(sock);\n\t\t\tthis.genaieRecovery.connected(genaieWhatsAppSecurityStatus());\n\t\t\tgenaieNoteWhatsAppWebVersionConnected({ authDir: this.authDir });\n\t\t\tconst genaieDetachTransport = connection.unregisterTransportActivity;\n\t\t\tconst genaieDetachRecovery = this.genaieRecovery.observeSocket(sock, reason => this.forceClose(reason));\n\t\t\tconnection.unregisterTransportActivity = () => { genaieDetachRecovery(); genaieDetachTransport?.(); };');
  method('\tresolveCloseDecision(reason) {', '\n\tresolveSetupErrorDecision(error) {', `\tresolveCloseDecision(reason) {
\t\tif (reason === "aborted" || this.isStopRequested()) return "aborted";
\t\tconst normalized = this.normalizeCloseReason(reason);
\t\tconst decision = this.genaieRecovery.failure({ statusCode: normalized.statusCode, isLoggedOut: normalized.isLoggedOut });
\t\tthis.reconnectAttempts = decision.reconnectAttempts;
\t\treturn { ...decision, normalized };
\t}`);
  method('\tresolveSetupErrorDecision(error) {', '\n\tconsumeReconnectAttempt() {', `\tresolveSetupErrorDecision(error) {
\t\tif (this.isStopRequested()) return "aborted";
\t\tconst decision = this.genaieRecovery.setupDecision(error, getStatusCode);
\t\tif (decision) this.reconnectAttempts = decision.reconnectAttempts;
\t\treturn decision;
\t}`);
  method('\tconsumeReconnectAttempt() {', '\n\tforceClose(reason) {', `\tconsumeReconnectAttempt() {
\t\tconst decision = this.genaieRecovery.failure({ phase: "setup" });
\t\tthis.reconnectAttempts = decision.reconnectAttempts;
\t\treturn decision;
\t}`);
  replace('\t\t\tif (transportStaleForMs <= this.transportTimeoutMs && appSilentForMs <= appSilenceTimeoutMs) return;', '\t\t\tif (transportStaleForMs <= this.transportTimeoutMs) return;');
  method('\t\tif (statusCode === LOGGED_OUT_STATUS) {', '\n\t\treturn {\n\t\t\toutcome: "failed",\n\t\t\tmessage: formatError(err),', `\t\tif (statusCode === LOGGED_OUT_STATUS) {
\t\t\tcloseWaSocket(currentSock);
\t\t\tgenaieNoteWhatsAppLogin(params.authDir, { statusCode: 401 });
\t\t\treturn { outcome: "logged-out", statusCode: 401, message: "WhatsApp authentication requires operator-assisted linking; saved credentials preserved.", error: err };
\t\t}`);
  replace('\t\t\tif (restartKind === "post-pairing") postPairingRestarted = true;', '\t\t\tif (restartKind === "post-pairing") {\n\t\t\t\tawait params.waitForCredentialPersistence?.();\n\t\t\t\tthrowIfCredentialPersistenceFailed(params.getCredentialPersistenceFailure);\n\t\t\t\tif (await waitForCredsSaveQueueWithTimeout(params.authDir) === "timed_out") throw new WhatsAppAuthUnstableError("WhatsApp credentials are still saving; retry linking later.");\n\t\t\t\tpostPairingRestarted = true;\n\t\t\t}');
  replace('\t\treturn {\n\t\t\toutcome: "connected",', '\t\tgenaieNoteWhatsAppLogin(params.authDir);\n\t\treturn {\n\t\t\toutcome: "connected",');
  return `${marker}\nimport { createWhatsAppRecovery as genaieCreateWhatsAppRecovery, noteWhatsAppLogin as genaieNoteWhatsAppLogin } from ${JSON.stringify(RECOVERY_HELPER)};\nimport { requestWhatsAppWebVersionRefresh as genaieRefreshWhatsAppWebVersion, noteWhatsAppWebVersionConnected as genaieNoteWhatsAppWebVersionConnected } from ${JSON.stringify(WEB_VERSION_HELPER)};\nimport { createWhatsAppHealthAudit as genaieCreateRecoveryAudit } from ${JSON.stringify(HEALTH_HELPER)};\nimport { whatsAppSecurityStatus as genaieWhatsAppSecurityStatus } from ${JSON.stringify(SECURITY_HELPER)};\n` + source;
}

const LOADER_KEY = Symbol.for('genaie.whatsapp.compatibility-loader');
const LOADER_PROFILE = `${SUPPORTED_WHATSAPP_VERSION}:patched-transport-v2`;
if (globalThis[LOADER_KEY] && globalThis[LOADER_KEY] !== LOADER_PROFILE) throw new Error('Conflicting WhatsApp security loaders');
if (!globalThis[LOADER_KEY]) {
registerHooks({
  resolve: createWhatsAppTransportResolver({ verified: noteVerifiedWhatsAppTransport }),
  load(url, context, nextLoad) {
    rejectUnverifiedBaileysLoad(url);
    const result = nextLoad(url, context);
    if (result.format !== 'module' || !url.includes('/@openclaw/whatsapp/')) return result;
    const packageUrl = url.slice(0, url.indexOf('/@openclaw/whatsapp/') + '/@openclaw/whatsapp/'.length);
    if (!checkedPackages.has(packageUrl)) {
      const version = JSON.parse(readFileSync(new URL('package.json', packageUrl), 'utf8')).version;
      if (version !== SUPPORTED_WHATSAPP_VERSION) throw new Error(`WhatsApp compatibility code requires adapter ${SUPPORTED_WHATSAPP_VERSION}; review the patch before upgrading`);
      checkedPackages.add(packageUrl);
    }
    const source = typeof result.source === 'string' ? result.source : new TextDecoder().decode(result.source);
    const socketModule = /\/socket-close-[^/]+\.mjs$/.test(url);
    if (/\bmakeWASocket\s*\(/.test(source) && !socketModule) throw new Error('WhatsApp security configuration error: unexpected socket factory; refusing an unprotected socket');
    const patch = /\/monitor-[^/]+\.mjs$/.test(url) ? patchWhatsAppMonitor : /\/auth-store-[^/]+\.mjs$/.test(url) ? patchWhatsAppIdentity : /\/normalize-target-[^/]+\.mjs$/.test(url) ? patchWhatsAppTargets : socketModule ? patchWhatsAppSocketSecurity : source.includes('var WhatsAppConnectionController = class {') ? patchWhatsAppConnectionRecovery : /\/login-[^/]+\.mjs$/.test(url) && source.includes('Session logged out; cache cleared. Re-run login.') ? patchWhatsAppLoginHints : null;
    if (!patch && /\/login-qr-[^/]+\.mjs$/.test(url) && process.env.GENAIE_WHATSAPP_HEALTH_AUDIT !== '0') {
      try { return { ...result, source: patchWhatsAppPairingLogin(source) }; }
      catch { console.warn('[whatsapp-health] QR login observer unavailable; review adapter compatibility'); }
    }
    if (!patch) return result;
    let patched = patch(source);
    // Observation cannot bypass security or prevent an otherwise healthy login.
    if (process.env.GENAIE_WHATSAPP_HEALTH_AUDIT !== '0') try {
      if (socketModule) patched = patchWhatsAppPairingSockets(patched);
      if (source.includes('var WhatsAppConnectionController = class {')) patched = patchWhatsAppPairingController(patched);
    } catch { console.warn('[whatsapp-health] pairing socket observer unavailable; review adapter compatibility'); }
    if (socketModule && process.env.GENAIE_WHATSAPP_WEB_VERSION !== '0') patched = patchWhatsAppWebVersion(patched);
    if (patch === patchWhatsAppMonitor) patched = patchWhatsAppRecoveryHints(patchWhatsAppHealthAudit(patched));
    if (patch === patchWhatsAppMonitor && process.env.GENAIE_WHATSAPP_HEALTH_AUDIT !== '0') {
      try { patched = patchWhatsAppDecryptionAudit(patched); }
      catch { console.warn('[whatsapp-health] decryption observer unavailable; review adapter compatibility'); }
    }
    if (patch === patchWhatsAppMonitor && process.env.GENAIE_GROUP_ACTIVITY !== '0') {
      try { patched = patchWhatsAppGroupActivity(patched); }
      catch { console.warn('[whatsapp-activity] collection integration unavailable; review adapter compatibility'); }
    }
    if (patch === patchWhatsAppMonitor && process.env.GENAIE_GROUP_DISCOVERY !== '0') {
      try { patched = patchWhatsAppGroupDiscovery(patched); }
      catch { console.warn('[whatsapp-groups] discovery integration unavailable; review adapter compatibility'); }
    }
    if (patch === patchWhatsAppMonitor && process.env.GENAIE_GROUP_ACTIONS !== '0') {
      try { patched = patchWhatsAppGroupActions(patched); }
      catch { console.warn('[whatsapp-group-actions] group actions unavailable; review adapter compatibility'); }
    }
    if (patch === patchWhatsAppMonitor && process.env.GENAIE_HUMAN_TAKEOVER !== '0') {
      try { patched = patchWhatsAppHumanTakeover(patched); }
      catch { console.warn('[whatsapp-takeover] detection unavailable; review adapter compatibility'); }
    }
    if (patch === patchWhatsAppMonitor && process.env.GENAIE_WHATSAPP_CACHE_CLEANUP === '1') patched = patchWhatsAppCacheCleanup(patched);
    return { ...result, source: patched };
  },
});
globalThis[LOADER_KEY] = LOADER_PROFILE;
}
