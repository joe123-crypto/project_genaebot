import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';

const root = process.env.GENAIE_OPENCLAW_ROOT;
if (process.env.GENAIE_REQUIRE_INTEGRATION === '1' && !root) throw new Error('Pinned runtime is required.');

test('installed public review keeps system ownership and uses the scoped maintenance context', { skip: !root }, () => {
  const dist = path.join(root, 'dist');
  const filename = fs.readdirSync(dist).find(name => name.startsWith('skill-collection-review-monitor-') && name.endsWith('.mjs'));
  const source = fs.readFileSync(path.join(dist, filename), 'utf8');
  const start = source.indexOf('function* resolveSkillCollectionReviewMonitorSpecs(');
  assert.ok(start >= 0);
  const body = source.slice(start, source.indexOf('//#endregion', start));
  const run = new Function('cfg', `
    const resolveHeartbeatSchedulerSeed = () => 'fixture';
    const partitionSystemMonitors = () => ({retained: new Map()});
    const skillCollectionReviewMonitorAgentId = job => job.declarationKey?.slice(24);
    const resolveSkillWorkshopConfig = () => ({autonomous:{mode:'auto'}});
    const getCurrentPluginMetadataSnapshot = () => [];
    const listAgentIds = cfg => Object.keys(cfg.agents.entries);
    const hasEligibleSkillCollectionReviewRuntime = () => true;
    const hasStoredExecutionPreference = () => false;
    const resolveHeartbeatPhaseMs = ({agentId}) => agentId === 'public' ? 123 : 456;
    const SKILL_COLLECTION_REVIEW_EVERY_MS = 604800000;
    const SKILL_COLLECTION_REVIEW_DECLARATION_PREFIX = 'skill-collection-review:';
    const SKILL_WORKSHOP_MAINTENANCE_PROMPT = 'fixture';
    const SKILL_WORKSHOP_MAINTENANCE_TOOLS = ['ls','read','write'];
    ${body}
    return [...resolveSkillCollectionReviewMonitorSpecs(cfg, [])];
  `);
  const cfg = {agents:{entries:{main:{},public:{tools:{allow:['public_service']}},'public-maintenance':{}}}};
  const before = JSON.stringify(cfg);
  const jobs = run(cfg);
  assert.deepEqual(jobs.map(j => j.agentId), ['main','public']);
  const publicJob = jobs.find(j => j.agentId === 'public').input;
  assert.equal(publicJob.declarationKey, 'skill-collection-review:public');
  assert.equal(publicJob.name, 'skill-collection-review-public');
  assert.equal(publicJob.agentId, 'public');
  assert.equal(publicJob.schedule.anchorMs, 123);
  assert.equal(publicJob.schedule.everyMs, 604800000);
  assert.equal(JSON.stringify(cfg), before);
  const server = fs.readdirSync(dist).filter(name => name.startsWith('server-cron-') && name.endsWith('.mjs'))
    .map(name => fs.readFileSync(path.join(dist,name),'utf8')).find(s => s.includes('const reviewAgentId = skillCollectionReviewMonitorAgentId(job);'));
  assert.ok(server.includes('const executionRoot = reviewAgentId ? resolveWorkshopSkillsDir(runtimeConfig, reviewAgentId) : void 0;'));
});

test('installed execution callback routes existing public-owned monitors through maintenance', { skip: !root }, async () => {
  const dist = path.join(root, 'dist');
  const server = fs.readdirSync(dist).filter(name => name.startsWith('server-cron-') && name.endsWith('.mjs'))
    .map(name => fs.readFileSync(path.join(dist, name), 'utf8')).find(s => s.includes('const reviewAgentId = skillCollectionReviewMonitorAgentId(job);'));
  const start = server.indexOf('runIsolatedAgentJob: async (request) => {');
  const end = server.indexOf('\n\t\trunCommandJob:', start);
  assert.ok(start >= 0 && end > start);
  const callback = server.slice(start + 'runIsolatedAgentJob: '.length, end).trim().replace(/,$/, '');
  const make = new Function('cfg', `
    const resolveCronAgent = agentId => ({agentId, cfg});
    const resolveCronSessionTargetSessionKey = () => undefined;
    const skillCollectionReviewMonitorAgentId = job => job.declarationKey?.startsWith('skill-collection-review:') ? job.declarationKey.slice(24) : undefined;
    const resolveSkillWorkshopConfig = cfg => ({autonomous:{mode:cfg.mode ?? 'auto'}});
    const resolveWorkshopSkillsDir = (cfg, agentId) => '/agents/' + agentId + '/workshop-skills';
    const fs = {mkdir: async () => {}};
    const params = {deps:{}};
    const bumpSkillsSnapshotVersion = () => {};
    const runCronIsolatedAgentTurn = async input => ({agentId:input.agentId, executionRoot:input.executionRoot, job:input.job, sessionKey:input.sessionKey});
    return (${callback});
  `);
  const cfg = {agents:{entries:{public:{tools:{allow:['public_service']}},'public-maintenance':{tools:{allow:['read','write'],fs:{workspaceOnly:true}}}}}};
  const before = JSON.stringify(cfg);
  const job = {id:'existing-public-monitor',agentId:'public',declarationKey:'skill-collection-review:public',sessionTarget:'isolated'};
  const result = await make(cfg)({job});
  assert.equal(result.agentId, 'public-maintenance');
  assert.equal(result.executionRoot, '/agents/public/workshop-skills');
  assert.equal(result.sessionKey, 'cron:existing-public-monitor');
  assert.equal(result.job, job);
  assert.equal(job.agentId, 'public');
  assert.equal(JSON.stringify(cfg), before);
  const ordinary = await make(cfg)({job:{...job,declarationKey:undefined}});
  assert.equal(ordinary.agentId, 'public');
  assert.equal(ordinary.executionRoot, undefined);
  assert.equal((await make({agents:{entries:{public:{}}}})({job})).agentId, 'public');
  assert.equal((await make({...cfg,mode:'off'})({job})).status, 'skipped');
});
