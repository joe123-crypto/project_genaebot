// GHSA-mchp-4q3r-rw7m: received messages must never be retry material.
// Required for every socket, including pairing and captured plugin runtimes.
export const WHATSAPP_SECURITY_PROFILE = 'retry-mitigation-v1';
// OpenClaw's synchronous plugin importer can evaluate the same helper through
// both native ESM and jiti. Verification belongs to the process, not either
// module cache. Worker processes still verify their own resolved transport.
const KEY = Symbol.for('genaie.whatsapp.verified-transport.v2');
const runtime = process[KEY] ??= { patchedTransport: false, announcedProfile: null };

export function noteVerifiedWhatsAppTransport(profile) {
  if (profile?.versions?.baileys !== '7.0.2' || profile?.versions?.libsignal !== '6.0.1') throw new Error('Unverified WhatsApp retry transport');
  runtime.patchedTransport = true;
}

export function whatsAppSecurityStatus() {
  return { securityProfile: runtime.patchedTransport ? 'patched-transport-v2' : WHATSAPP_SECURITY_PROFILE,
    baileysVersion: runtime.patchedTransport ? '7.0.2' : null, libsignalVersion: runtime.patchedTransport ? '6.0.1' : null };
}

export function secureWhatsAppSocketOptions(options) {
  if (!options || typeof options !== 'object') throw new Error('WhatsApp security configuration unavailable');
  const profile = whatsAppSecurityStatus().securityProfile;
  if (runtime.announcedProfile !== profile) {
    runtime.announcedProfile = profile;
    process.stderr.write(`[whatsapp-security] ${profile} active; unverified retry lookup disabled.\n`);
  }
  return { ...options, enableRecentMessageCache: runtime.patchedTransport, getMessage: async () => undefined };
}
