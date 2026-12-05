// GHSA-mchp-4q3r-rw7m: received messages must never be retry material.
// Required for every socket, including pairing and captured plugin runtimes.
export const WHATSAPP_SECURITY_PROFILE = 'retry-mitigation-v1';
let announced = false;
let patchedTransport = false;

export function noteVerifiedWhatsAppTransport(profile) {
  if (profile?.versions?.baileys !== '7.0.2' || profile?.versions?.libsignal !== '6.0.1') throw new Error('Unverified WhatsApp retry transport');
  patchedTransport = true;
}

export function whatsAppSecurityStatus() {
  return { securityProfile: patchedTransport ? 'patched-transport-v2' : WHATSAPP_SECURITY_PROFILE,
    baileysVersion: patchedTransport ? '7.0.2' : null, libsignalVersion: patchedTransport ? '6.0.1' : null };
}

export function secureWhatsAppSocketOptions(options) {
  if (!options || typeof options !== 'object') throw new Error('WhatsApp security configuration unavailable');
  if (!announced) {
    announced = true;
    process.stderr.write(`[whatsapp-security] ${patchedTransport ? 'patched-transport-v2' : WHATSAPP_SECURITY_PROFILE} active; unverified retry lookup disabled.\n`);
  }
  return { ...options, enableRecentMessageCache: patchedTransport, getMessage: async () => undefined };
}
