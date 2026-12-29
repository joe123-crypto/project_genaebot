// Extracted verbatim from @openclaw/whatsapp 2026.9.9 socket-close-CT__V2fz.mjs.
// Offline audit contract fixture; tests supply dependencies.
async function createWaSocketInternal(printQr, verbose, opts, receiveMode) {
	const baseLogger = getChildLogger({ module: "baileys" }, { level: verbose ? "info" : "silent" });
	const logger = toPinoLikeLogger(baseLogger, verbose ? "info" : "silent");
	const authDir = resolveUserPath(opts.authDir ?? resolveDefaultWebAuthDir());
	await rejectUnsafeWebCredsPath(authDir);
	await opts.beforeCredentialPersistence?.();
	await ensureDir(authDir);
	const sessionLogger = getChildLogger({ module: "web-session" });
	if (await waitForCredsSaveQueueWithTimeout(authDir) === "timed_out") sessionLogger.warn({ authDir }, CREDS_FLUSH_TIMEOUT_MESSAGE);
	else {
		await rejectUnsafeWebCredsPath(authDir);
		await restoreCredsFromBackupIfNeeded(authDir, { beforeCredentialPersistence: opts.beforeCredentialPersistence });
	}
	await rejectUnsafeWebCredsPath(authDir);
	const { state } = await useMultiFileAuthState(authDir);
	const saveCreds = async () => {
		await writeCredsJsonAtomically(authDir, state.creds);
	};
	const { version } = await fetchLatestBaileysVersion();
	const waWebSocketUrl = resolveWaWebSocketUrl(opts.waWebSocketUrl) ?? resolveEnvWaWebSocketUrl();
	const fetchAgent = createNodeProxyAgent({
		mode: "env",
		protocol: "https"
	});
	const agent = resolveEnvProxyAgent(sessionLogger, WHATSAPP_WEBSOCKET_PROXY_TARGET);
	const socketTiming = {
		keepAliveIntervalMs: opts.keepAliveIntervalMs ?? DEFAULT_WHATSAPP_SOCKET_TIMING.keepAliveIntervalMs,
		connectTimeoutMs: opts.connectTimeoutMs ?? DEFAULT_WHATSAPP_SOCKET_TIMING.connectTimeoutMs,
		defaultQueryTimeoutMs: opts.defaultQueryTimeoutMs ?? DEFAULT_WHATSAPP_SOCKET_TIMING.defaultQueryTimeoutMs
	};
	const socketRef = {};
	let pendingSocketAbort;
	const reportCredentialPersistenceError = (error) => {
		if (socketRef.current) abortSocketAfterCredentialPersistenceFailure(socketRef.current, error);
		else pendingSocketAbort = { error };
		opts.onCredentialPersistenceError?.(error);
	};
	const persistedSignalKeys = opts.beforeCredentialPersistence ? {
		...state.keys,
		async set(data) {
			await opts.beforeCredentialPersistence?.();
			await state.keys.set(data);
		}
	} : state.keys;
	const cachedSignalKeys = makeCacheableSignalKeyStore(persistedSignalKeys, logger);
	const signalKeys = opts.beforeCredentialPersistence ? {
		...cachedSignalKeys,
		get(type, ids) {
			const task = Promise.resolve(cachedSignalKeys.get(type, ids));
			opts.onCredentialPersistenceTask?.(task);
			return task;
		},
		set(data) {
			const task = (async () => {
				try {
					await cachedSignalKeys.set(data);
				} catch (error) {
					reportCredentialPersistenceError(error);
					throw error;
				}
			})();
			opts.onCredentialPersistenceTask?.(task);
			return task;
		}
	} : cachedSignalKeys;
	const makeSignalRepository = opts.onCredentialPersistenceTask ? (...args) => {
		const repository = createBaileysSignalRepository(...args);
		const storeLidPnMappings = repository.lidMapping.storeLIDPNMappings.bind(repository.lidMapping);
		repository.lidMapping.storeLIDPNMappings = (...storeArgs) => {
			const task = storeLidPnMappings(...storeArgs);
			opts.onCredentialPersistenceTask?.(task);
			task.then(void 0, reportCredentialPersistenceError);
			return task;
		};
		const migrateSession = repository.migrateSession.bind(repository);
		repository.migrateSession = (...migrateArgs) => {
			const task = migrateSession(...migrateArgs);
			opts.onCredentialPersistenceTask?.(task);
			task.then(void 0, reportCredentialPersistenceError);
			return task;
		};
		return repository;
	} : void 0;
	const sock = makeWASocket({
		auth: {
			creds: state.creds,
			keys: signalKeys
		},
		version,
		logger,
		printQRInTerminal: false,
		browser: [
			"openclaw",
			"cli",
			VERSION
		],
		syncFullHistory: false,
		fireInitQueries: receiveMode !== "directory",
		markOnlineOnConnect: false,
		...socketTiming,
		agent,
		fetchAgent,
		...makeSignalRepository ? { makeSignalRepository } : {},
		...waWebSocketUrl ? { waWebSocketUrl } : {},
		...opts.getMessage ? { getMessage: opts.getMessage } : {},
		...opts.cachedGroupMetadata ? { cachedGroupMetadata: opts.cachedGroupMetadata } : {}
	});
	if (receiveMode === "directory") for (const event of [
		"CB:message",
		"CB:call",
		"CB:receipt",
		"CB:notification",
		"CB:ack,class:message",
		"CB:presence",
		"CB:chatstate",
		"CB:ib,,dirty",
		"CB:ib,,offline_preview",
		"CB:ib,,offline",
		"CB:ib,,edge_routing"
	]) sock.ws.removeAllListeners(event);
	socketRef.current = sock;
	if (pendingSocketAbort) abortSocketAfterCredentialPersistenceFailure(sock, pendingSocketAbort.error);
	sock.ev.on("creds.update", () => enqueueCredsSave(authDir, () => safeSaveCreds({
		authDir,
		saveCreds,
		logger: sessionLogger,
		beforeCredentialPersistence: opts.beforeCredentialPersistence
	}), (err) => {
		sessionLogger.warn({ error: String(err) }, "WhatsApp creds save queue error");
		reportCredentialPersistenceError(err);
	}));
	sock.ev.on("connection.update", (update) => {
		try {
			const { connection, lastDisconnect, qr } = update;
			if (qr) {
				opts.onQr?.(qr);
				if (printQr) {
					console.log("Open the WhatsApp app, go to Linked Devices, then scan this QR:");
					printTerminalQr(qr).catch((err) => {
						sessionLogger.warn({ error: String(err) }, "failed rendering WhatsApp QR");
					});
				}
			}
			if (connection === "close") {
				agent?.destroy();
				fetchAgent?.destroy();
				if (getStatusCode(lastDisconnect?.error) === LOGGED_OUT_STATUS) console.error(danger(`WhatsApp session logged out. Run: ${formatCliCommand("openclaw channels login")}`));
			}
			if (connection === "open" && verbose) console.log(success("WhatsApp Web connected."));
		} catch (err) {
			sessionLogger.error({ error: String(err) }, "connection.update handler error");
		}
	});
	if (sock.ws && typeof sock.ws.on === "function") sock.ws.on("error", (err) => {
		sessionLogger.error({ error: String(err) }, "WebSocket error");
	});
	return sock;
}
