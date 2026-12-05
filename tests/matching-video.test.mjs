import test from 'node:test';
import assert from 'node:assert/strict';
import { promises as fs } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { fileURLToPath } from 'node:url';
import { VideoTasks } from '../dsh-plugin/video-tasks.mjs';

const hash = bytes => createHash('sha256').update(bytes).digest('hex');

test('C003 and P001 load their registered image assets without deployment or network', async () => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'creative-skill-assets-'));
  const skillRoot = fileURLToPath(new URL('../.agents/skills/', import.meta.url));
  const tasks = new VideoTasks({}, { runsRoot: root, skillRoot }, {
    credentials: async () => { throw new Error('Credentials must not be requested'); },
    fetch: async () => { throw new Error('Network must not be used'); }
  });
  try {
    for (const [skill, assetId, label] of [
      ['ecommerce-hosts', 'Z001-C003-original-image', 'host'],
      ['ecommerce-locations', 'P001-room-image', 'room']
    ]) {
      const manifest = JSON.parse(await fs.readFile(path.join(skillRoot, skill, 'assets.json'), 'utf8'));
      const asset = await tasks.skillAsset(skill, assetId, root, label, 'reference_image');
      const source = manifest.assets[assetId].file.toLowerCase();
      const png = source.endsWith('.png');
      assert.equal(asset.mediaType, png ? 'image/png' : 'image/jpeg');
      assert.equal(asset.bytes, manifest.assets[assetId].bytes);
      assert.equal(asset.sha256, manifest.assets[assetId].sha256);
      assert.equal(asset.kind, label === 'host' ? 'original' : undefined);
      const saved = await fs.readFile(path.join(root, asset.file));
      assert.equal(saved.subarray(0, png ? 8 : 3).toString('hex'), png ? '89504e470d0a1a0a' : 'ffd8ff');
      assert.equal(hash(saved), manifest.assets[assetId].sha256);
    }
  } finally { await fs.rm(root, { recursive: true, force: true }); }
});

test('default asset directories follow the running DSH home, with explicit overrides retained', () => {
  const before = process.env.DSH_HOME;
  try {
    process.env.DSH_HOME = path.join(os.tmpdir(), 'isolated-dsh-test');
    const tasks = new VideoTasks({});
    assert.equal(tasks.skillsRoot, path.join(process.env.DSH_HOME, 'skills'));
    assert.equal(tasks.root, path.join(process.env.DSH_HOME, 'ads-video/runs'));
    assert.equal(tasks.cacheRoot, path.join(process.env.DSH_HOME, 'ads-video/assets'));
    const explicit = new VideoTasks({}, { skillRoot: path.join(os.tmpdir(), 'explicit-skills') });
    assert.equal(explicit.skillsRoot, path.join(os.tmpdir(), 'explicit-skills'));
  } finally {
    if (before === undefined) delete process.env.DSH_HOME;
    else process.env.DSH_HOME = before;
  }
});
async function fixture() {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'matching-video-'));
  const runId = 'ads-' + 'a'.repeat(16), sessionId = 'session';
  const tasks = new VideoTasks({ sessionController: { resolveAgent: async () => ({}) } },
    { runsRoot: path.join(root, 'runs'), skillRoot: path.join(root, 'skills') },
    { credentials: async () => ({ key: 'test', ref: 'test', base: 'https://invalid.example' }),
      fetch: async () => { throw new Error('Network must not be used'); } });
  const bytes = Buffer.from('reference-image');
  const skillDir = path.join(root, 'skills', 'ecommerce-locations');
  await fs.mkdir(skillDir, { recursive: true });
  await fs.writeFile(path.join(skillDir, 'room.png'), bytes);
  await fs.writeFile(path.join(skillDir, 'assets.json'), JSON.stringify({ assets: {
    'P001-room-image': { file: 'room.png', sha256: hash(bytes), bytes: bytes.length }
  } }));
  const args = { runId, sessionId, attemptId: 'step_final-dsh-match' };
  const upload = (assetId, content = bytes, identity = args) => tasks.upload({ ...identity, assetId, mediaType: 'image/png',
    total: content.length, offset: 0, sha256: hash(content), data: content.toString('base64') });
  const request = { ...args, director: 'Only the selected objects appear.', userPrompt: 'Image 3 is the matching object.',
    creativeAssets: [{ skill: 'ecommerce-locations', assetId: 'P001-room-image', label: 'room', role: 'reference_image' }],
    products: ['product-01'], matching: [{ assetId: 'matching-01', 说明: 'Use this object; retain its finish.' }],
    settings: { ratio: '9:16', resolution: '720p', duration: 15, generate_audio: false } };
  return { root, tasks, args, request, upload, bytes };
}

test('matching references survive upload, prepare and actual provider request assembly', async () => {
  const f = await fixture();
  try {
    await f.upload('product-01'); await f.upload('matching-01');
    const state = await f.tasks.prepare(f.request);
    assert.deepEqual(state.assets.map(x => x.assetId), ['product-01', 'P001-room-image', 'matching-01']);
    assert.equal(state.assets[2].description, f.request.matching[0].说明);
    assert.equal(state.assets[2].label, 'matching');
    assert.equal((await f.tasks.prepare(f.request)).requestHash, state.requestHash);
    await assert.rejects(f.tasks.prepare({ ...f.request, matching: [{ assetId: 'matching-01', 说明: 'Different purpose' }] }), /different inputs/);
    let submitted = 0;
    f.tasks.mediaURL = async asset => ({ url: `https://invalid.example/${asset.assetId}`, transport: 'test' });
    f.tasks.providerRequest = async (method, suffix, body) => {
      submitted++;
      assert.equal(method, 'POST');
      assert.deepEqual(body.content.filter(x => x.type === 'image_url').map(x => x.image_url.url),
        ['product-01', 'P001-room-image', 'matching-01'].map(id => `https://invalid.example/${id}`));
      assert.match(body.content.at(-1).text, /Image 3 is the matching object/);
      return { id: 'test-task' };
    };
    assert.equal((await f.tasks.submit(f.args)).taskId, 'test-task');
    await f.tasks.submit(f.args); assert.equal(submitted, 1);
    const evidence = JSON.parse(await fs.readFile(path.join(f.tasks.location(f.args), 'submitted-inputs.json'), 'utf8'));
    assert.equal(evidence.assets[2].description, f.request.matching[0].说明);
  } finally { await fs.rm(f.root, { recursive: true, force: true }); }
});

test('matching uploads retain immutable bytes and reject path-like IDs', async () => {
  const f = await fixture();
  try {
    await f.upload('matching-01');
    await assert.rejects(f.upload('matching-01', Buffer.from('different')), /immutable/);
    await assert.rejects(f.upload('../matching-01'), /Invalid image asset/);
    await f.upload('generated-01');
    const processed = { ...f.args, attemptId: 'step0-input' };
    await f.upload('matching-01', f.bytes, processed);
    const metadata = JSON.parse(await fs.readFile(path.join(f.tasks.location(processed), 'inputs/matching-01.json'), 'utf8'));
    assert.equal(metadata.sha256, hash(f.bytes));
    assert.equal(metadata.assetId, 'matching-01');
  } finally { await fs.rm(f.root, { recursive: true, force: true }); }
});

test('abandon only retires unsubmitted preparations and cannot trigger generation', async () => {
  const f = await fixture();
  try {
    await f.upload('product-01'); await f.upload('matching-01'); await f.tasks.prepare(f.request);
    assert.equal((await f.tasks.handle('video/abandon', f.args)).status, 'abandoned');
    assert.equal((await f.tasks.abandon(f.args)).status, 'abandoned');
    assert.equal((await f.tasks.status(f.args)).status, 'abandoned');
    await assert.rejects(f.tasks.submit(f.args), /not prepared/);
    const file = path.join(f.tasks.location(f.args), 'task.json');
    const state = JSON.parse(await fs.readFile(file, 'utf8'));
    for (const status of ['submission-unknown', 'queued', 'running', 'succeeded']) {
      await fs.writeFile(file, JSON.stringify({ ...state, status, taskId: status === 'submission-unknown' ? undefined : 'cgt-existing' }));
      await assert.rejects(f.tasks.abandon(f.args), /unsubmitted prepared/);
    }
  } finally { await fs.rm(f.root, { recursive: true, force: true }); }
});

test('manual reconciliation queries an existing task without creating another', async () => {
  const f = await fixture();
  try {
    await f.upload('product-01'); await f.upload('matching-01'); await f.tasks.prepare(f.request);
    const file = path.join(f.tasks.location(f.args), 'task.json');
    const state = JSON.parse(await fs.readFile(file, 'utf8'));
    await fs.writeFile(file, JSON.stringify({ ...state, status: 'submission-unknown', submittedAt: new Date().toISOString() }));
    const calls = [];
    f.tasks.providerRequest = async (method, suffix) => {
      calls.push(method);
      assert.equal(suffix, '/cgt-existing');
      return { id: 'cgt-existing', status: 'running', model: state.model, ...state.settings };
    };
    await assert.rejects(f.tasks.reconcile({ ...f.args, taskId: 'cgt-existing' }), /Confirm/);
    const result = await f.tasks.handle('video/reconcile', { ...f.args, taskId: 'cgt-existing', confirmed: true });
    assert.equal(result.taskId, 'cgt-existing');
    assert.equal(result.status, 'running');
    assert.equal(result.reconciliation.confirmedByCaller, true);
    await f.tasks.reconcile({ ...f.args, taskId: 'cgt-existing', confirmed: true });
    assert.deepEqual(calls, ['GET']);
    await assert.rejects(f.tasks.reconcile({ ...f.args, taskId: 'cgt-other', confirmed: true }), /unknown submission/);
  } finally { await fs.rm(f.root, { recursive: true, force: true }); }
});

test('manual reconciliation refuses provider model or settings drift', async () => {
  const f = await fixture();
  try {
    await f.upload('product-01'); await f.upload('matching-01'); await f.tasks.prepare(f.request);
    const file = path.join(f.tasks.location(f.args), 'task.json');
    const state = JSON.parse(await fs.readFile(file, 'utf8'));
    await fs.writeFile(file, JSON.stringify({ ...state, status: 'submission-unknown' }));
    for (const changed of [{ model: 'another-model' }, { duration: 10 }]) {
      f.tasks.providerRequest = async (method) => {
        assert.equal(method, 'GET');
        return { id: 'cgt-existing', status: 'running', model: state.model, ...state.settings, ...changed };
      };
      await assert.rejects(f.tasks.reconcile({ ...f.args, taskId: 'cgt-existing', confirmed: true }), /differs/);
      const preserved = JSON.parse(await fs.readFile(file, 'utf8'));
      assert.equal(preserved.status, 'submission-unknown');
      assert.equal(preserved.taskId, undefined);
    }
  } finally { await fs.rm(f.root, { recursive: true, force: true }); }
});

test('status refuses provider task identity or configuration drift without overwriting state', async () => {
  const f = await fixture();
  try {
    await f.upload('product-01'); await f.upload('matching-01'); await f.tasks.prepare(f.request);
    const file = path.join(f.tasks.location(f.args), 'task.json');
    const prepared = JSON.parse(await fs.readFile(file, 'utf8'));
    await fs.writeFile(file, JSON.stringify({ ...prepared, status: 'queued', taskId: 'cgt-existing' }));
    const before = await fs.readFile(file, 'utf8');
    for (const changed of [{ id: 'cgt-other' }, { id: undefined }, { model: 'another-model' }, { duration: 10 }]) {
      f.tasks.providerRequest = async (method, suffix) => {
        assert.equal(method, 'GET'); assert.equal(suffix, '/cgt-existing');
        return { id: 'cgt-existing', status: 'running', model: prepared.model, ...prepared.settings, ...changed };
      };
      await assert.rejects(f.tasks.status(f.args), /mismatch|differs/);
      assert.equal(await fs.readFile(file, 'utf8'), before);
    }
    f.tasks.providerRequest = async () => ({ id: 'cgt-existing', status: 'running' });
    assert.equal((await f.tasks.status(f.args)).status, 'running');
  } finally { await fs.rm(f.root, { recursive: true, force: true }); }
});

test('server refuses missing matching uploads, duplicate references and image overflow', async () => {
  const f = await fixture();
  try {
    await f.upload('product-01');
    await assert.rejects(f.tasks.prepare(f.request), /ENOENT/);
    await assert.rejects(f.tasks.prepare({ ...f.request, matching: [...f.request.matching, ...f.request.matching] }), /Invalid matching/);
    const many = Array.from({ length: 8 }, (_, n) => ({ assetId: `matching-${String(n + 1).padStart(2, '0')}`, 说明: 'purpose' }));
    await assert.rejects(f.tasks.prepare({ ...f.request, matching: many }), /limit of 9/);
  } finally { await fs.rm(f.root, { recursive: true, force: true }); }
});
