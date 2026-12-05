// GHSA-mchp-4q3r-rw7m: received messages must never be retry material.
// Required for every socket, including pairing and captured plugin runtimes.
export const WHATSAPP_SECURITY_PROFILE = 'retry-mitigation-v1';
let announced = false;

export function secureWhatsAppSocketOptions(options) {
  if (!options || typeof options !== 'object') throw new Error('WhatsApp security configuration unavailable');
  if (!announced) {
    announced = true;
    console.info(`[whatsapp-security] ${WHATSAPP_SECURITY_PROFILE} active; recent-message cache and unverified retry lookup disabled.`);
  }
  return { ...options, enableRecentMessageCache: false, getMessage: async () => undefined };
}
