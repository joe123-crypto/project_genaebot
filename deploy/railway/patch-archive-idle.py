#!/usr/bin/env python3
"""Opt into five-minute retirement of retained archive/reclamation workers.

Only change the existing owner's idle deadline. Its active-operation drain,
native close/exit proof, lease cleanup and retained-map removal stay upstream.
Scoped canonical-validation workers without a retention callback keep their
original lifetime. A changed runtime contract must fail the image build.
"""

import argparse
import json
from pathlib import Path

VERSION = "2026.9.9"
MARKER = "// Genaie: five-minute retained archive-worker retirement (OpenClaw 2026.9.9)"
ANCHOR = """\tasync use(run) {
\t\tclearTimeout(this.idle);
\t\tthis.transport?.channel.ref();
\t\tconst operation = Promise.resolve().then(run);
\t\tthis.active = operation;
\t\ttry {
\t\t\treturn await operation;
\t\t} finally {
\t\t\tthis.active = void 0;
\t\t\tif (!this.revoked) {
\t\t\t\tthis.transport?.channel.unref();
\t\t\t\tthis.idle = setTimeout(this.onIdle, SQLITE_IDLE_HANDLE_TTL_MS);
\t\t\t\tthis.idle.unref();
\t\t\t}
\t\t}
\t}"""
REPLACEMENT = ANCHOR.replace(
    "setTimeout(this.onIdle, SQLITE_IDLE_HANDLE_TTL_MS)",
    'setTimeout(this.onIdle, process.env.GENAIE_ARCHIVE_IDLE_RETIREMENT === "1" && this.onRetired ? 300_000 : SQLITE_IDLE_HANDLE_TTL_MS)',
)
CONTRACT = (
    'const retained = resolveGlobalSingleton(Symbol.for("openclaw.sessionReclamationWorkers")',
    "retire: (worker) => {\n\t\t\t\tif (retained.get(key) === worker) retained.delete(key);",
    "new SqliteReclamationWorker(options, claim.identity, slot.execution, slot.retire)",
    "var SqliteReclamationWorker = class {",
    "this.onRetired = onRetired;",
    'this.close("idle-ttl").catch((error) => log.error(String(error)));',
    "await this.active?.catch(() => {});",
    "await runOpenClawAgentWorkerWrite(this.options, async () => {",
    'type: "close",\n\t\t\t\t\t\t\t\toperationId,',
    "await (transport.kind === \"pooled\" ? Promise.race([this.closed.promise, this.ended]) : this.ended);",
    "cleanupRetiredAgentDatabaseLease({",
    'throw new Error("SQLite reclamation Worker cleanup is uncertain; restart OpenClaw before deleting the owning agent")',
    "this.retired = true;",
    "this.unregisterAgent();\n\t\t\tthis.unregisterState();",
    "this.onRetired?.(this);",
)


def transform(source):
    for evidence in CONTRACT:
        if evidence not in source:
            raise ValueError("archive worker ownership/close contract changed")
    if MARKER in source:
        if source.count(MARKER) != 1 or source.count(REPLACEMENT) != 1 or ANCHOR in source:
            raise ValueError("archive retirement marker does not match its policy")
        return source
    if source.count(ANCHOR) != 1:
        raise ValueError("archive owner idle policy changed")
    return MARKER + "\n" + source.replace(ANCHOR, REPLACEMENT)


def patch(root, check=False):
    if json.loads((root / "package.json").read_text())["version"] != VERSION:
        raise ValueError("review archive retirement before upgrading OpenClaw")
    paths = [p for p in (root / "dist").glob("session-accessor.sqlite-reclamation-worker-*.mjs")
             if "var SqliteReclamationWorker = class {" in p.read_text()]
    if len(paths) != 1:
        raise ValueError("expected exactly one archive/reclamation owner implementation")
    path = paths[0]
    source = path.read_text()
    patched = transform(source)
    if check and patched != source:
        raise ValueError("archive idle patch is missing")
    if not check and patched != source:
        path.write_text(patched)
    return path


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    print("archive owner idle retirement verified:", patch(args.root, args.check).name)
