// Extracted verbatim from @openclaw/whatsapp 2026.9.9 dist/.setup/socket-close-CT__V2fz.mjs.
// Offline contract fixture; dependencies are supplied by the test harness.
async function createWaSocketInternal(printQr, verbose, opts, receiveMode) {
	await rejectUnsafeWebCredsPath(authDir);
	const { state } = await useMultiFileAuthState(authDir);
	const saveCreds = async () => {
		await writeCredsJsonAtomically(authDir, state.creds);
	};
	const { version } = await fetchLatestBaileysVersion();
	const waWebSocketUrl = resolveWaWebSocketUrl(opts.waWebSocketUrl) ?? resolveEnvWaWebSocketUrl();
	const agent = resolveEnvProxyAgent(sessionLogger, WHATSAPP_WEBSOCKET_PROXY_TARGET);
	const sock = makeWASocket({
		auth: {
			creds: state.creds,
			keys: signalKeys
		},
		version,
		logger,
		printQRInTerminal: false,
		agent,
		waWebSocketUrl
	});
	return sock;
}
