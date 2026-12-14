#!/usr/bin/env python3
"""Route the public system-owned skill review through its scoped maintenance agent."""
import argparse
import json
from pathlib import Path

VERSION = "2026.9.9"
MARKER = "// Genaie: public skill maintenance context (OpenClaw 2026.9.9)"
LOOP = '\tfor (const agentId of listAgentIds(cfg)) {\n\t\tconst configuredEligibility ='
LOOP_REPLACEMENT = '\tfor (const agentId of listAgentIds(cfg)) {\n\t\tif (agentId === "public-maintenance" && cfg.agents?.entries?.public) continue;\n\t\tconst configuredEligibility ='
CONTEXT = '\t\t\tconst { job } = request;\n\t\t\tconst { agentId, cfg: runtimeConfig } = resolveCronAgent(job.agentId);\n\t\t\tconst sessionKey = resolveCronSessionTargetSessionKey(job.sessionTarget) ?? `cron:${job.id}`;\n\t\t\tconst reviewAgentId = skillCollectionReviewMonitorAgentId(job);'
CONTEXT_REPLACEMENT = '\t\t\tconst { job } = request;\n\t\t\tconst reviewAgentId = skillCollectionReviewMonitorAgentId(job);\n\t\t\tconst ownerContext = resolveCronAgent(job.agentId);\n\t\t\tconst { agentId, cfg: runtimeConfig } = reviewAgentId === "public" && ownerContext.cfg.agents?.entries?.["public-maintenance"] ? resolveCronAgent("public-maintenance") : ownerContext;\n\t\t\tconst sessionKey = resolveCronSessionTargetSessionKey(job.sessionTarget) ?? `cron:${job.id}`;'
EXECUTION_ROOT = 'const executionRoot = reviewAgentId ? resolveWorkshopSkillsDir(runtimeConfig, agentId) : void 0;'
ROOT_REPLACEMENT = EXECUTION_ROOT.replace('runtimeConfig, agentId', 'runtimeConfig, reviewAgentId')


def transform(source, kind):
    changes = [(LOOP, LOOP_REPLACEMENT)] if kind == "monitor" else [(CONTEXT, CONTEXT_REPLACEMENT), (EXECUTION_ROOT, ROOT_REPLACEMENT)]
    if MARKER in source:
        if any(source.count(after) != 1 or before in source for before, after in changes):
            raise ValueError("skill maintenance patch marker does not match its scope")
        return source
    if any(source.count(before) != 1 for before, _ in changes):
        raise ValueError("skill maintenance runtime contract changed")
    for before, after in changes:
        source = source.replace(before, after)
    return MARKER + "\n" + source


def patch(root, check=False):
    if json.loads((root / "package.json").read_text())["version"] != VERSION:
        raise ValueError("review skill maintenance context before upgrading OpenClaw")
    paths = []
    for pattern, evidence, kind in [("skill-collection-review-monitor-*.mjs", "function* resolveSkillCollectionReviewMonitorSpecs(", "monitor"),
                                    ("server-cron-*.mjs", "const reviewAgentId = skillCollectionReviewMonitorAgentId(job);", "runtime")]:
        candidates = [p for p in (root / "dist").glob(pattern) if evidence in p.read_text()]
        if len(candidates) != 1:
            raise ValueError("expected exactly one skill maintenance %s module" % kind)
        path = candidates[0]
        source = path.read_text()
        updated = transform(source, kind)
        if check and updated != source:
            raise ValueError("skill maintenance context patch is missing")
        if not check and updated != source:
            path.write_text(updated)
        paths.append(path)
    return paths


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    print("public skill maintenance context verified:", ", ".join(p.name for p in patch(args.root, args.check)))
