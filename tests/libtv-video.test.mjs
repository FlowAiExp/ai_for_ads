import test from 'node:test';
import assert from 'node:assert/strict';
import { promises as fs } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { LibtvTasks, resolveLibtvSettings } from '../dsh-plugin/libtv-tasks.mjs';

const config = {
  projectId: '3a264d5c618948d79f9d52e708ec79c3',
  model: 'magi-2',
  models: { 'magi-2': { resolutions: ['1080p'], fixedResolution: '1080p', ratios: ['16:9', '9:16'], minDuration: 4, maxDuration: 30 } },
};

test('MAGI-2 fixes resolution to 1080p and validates duration/ratio', () => {
  assert.deepEqual(resolveLibtvSettings('magi-2', config, { ratio: '16:9', duration: 5, resolution: '720p' }),
    { ratio: '16:9', duration: 5, resolution: '1080p', count: 1 });
  assert.throws(() => resolveLibtvSettings('magi-2', config, { ratio: '16:9', duration: 3, resolution: '1080p' }), /duration/);
  assert.throws(() => resolveLibtvSettings('magi-2', config, { ratio: '1:1', duration: 5, resolution: '1080p' }), /ratio/);
  assert.throws(() => resolveLibtvSettings('unknown-model', config, { ratio: '16:9', duration: 5, resolution: '1080p' }), /no settings profile/);
});

test('LibTV prepare stores the forced profile and submit is idempotent', async () => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'libtv-tasks-'));
  const calls = [];
  const fakeClient = {
    callTool: async ({ name, arguments: args }) => {
      calls.push({ name, args });
      if (name === 'generate_video') return { structuredContent: { nodeId: 'video-node-1' } };
      if (name === 'read_node') return { structuredContent: { node: { data: { taskInfo: { taskId: 'task-1' } } } } };
      throw new Error(`unexpected tool ${name}`);
    },
    close: async () => {},
  };
  const tasks = new LibtvTasks({ credentials: { readRecord: async () => ({ kind: 'grant', payload: {
    type: 'mcp-oauth-grant', tokens: { access_token: 'token' }, expiresAt: Date.now() + 3600_000,
  } }) }, get: () => undefined }, { ...config, runsRoot: root }, { clientFactory: async () => fakeClient });
  const identity = { runId: 'ads-0000000000000009', sessionId: 's', attemptId: 'step_final-libtv-test' };
  const prepared = await tasks.prepare({ ...identity, prompt: 'test prompt', imageNodes: ['i-abc'], audioNodes: ['a-def'], settings: { ratio: '9:16', duration: 5, resolution: '720p' } });
  assert.equal(prepared.settings.resolution, '1080p');
  assert.equal(prepared.status, 'prepared');

  const submitted = await tasks.submit(identity);
  assert.equal(submitted.taskId, 'task-1');
  assert.equal(submitted.status, 'queued');
  assert.deepEqual(calls.map(call => call.name), ['generate_video', 'read_node']);
  assert.equal(calls[0].args.params.resolution, '1080p');
  assert.equal(calls[0].args.run, true);
  assert.deepEqual(calls[0].args.referenceImageNodes, ['i-abc']);
  assert.deepEqual(calls[0].args.referenceAudioNodes, ['a-def']);
  assert.equal(calls[0].args.intent, 'reference');

  const replay = await tasks.submit(identity);
  assert.equal(replay.taskId, 'task-1');
  assert.equal(calls.length, 2);
});

test('LibTV status falls back to the node when task_status is unavailable', async () => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'libtv-status-'));
  const dir = path.join(root, 'ads-0000000000000010', 'attempts', 'step_final-libtv-test', 'libtv');
  await fs.mkdir(dir, { recursive: true });
  const state = {
    runId: 'ads-0000000000000010', sessionId: 's', attemptId: 'step_final-libtv-test',
    projectId: config.projectId, model: 'magi-2',
    settings: { ratio: '16:9', duration: 4, resolution: '1080p', count: 1 },
    prompt: 'test', requestHash: 'x', status: 'running', provider: 'libtv',
    nodeId: 'video-node-1', taskId: 'task-1',
  };
  await fs.writeFile(path.join(dir, 'task.json'), JSON.stringify(state));
  const fakeClient = {
    callTool: async ({ name }) => {
      if (name === 'task_status') throw new Error('task service unavailable');
      if (name === 'read_node') return { structuredContent: { node: {
        data: { url: ['https://example.com/video.mp4'], taskInfo: { status: 2, loading: false } },
        resourceMeta: { items: [{ durationSec: 4.2 }] },
      } } };
      throw new Error(`unexpected tool ${name}`);
    },
    close: async () => {},
  };
  const tasks = new LibtvTasks({ credentials: { readRecord: async () => ({ kind: 'grant', payload: {
    type: 'mcp-oauth-grant', tokens: { access_token: 'token' }, expiresAt: Date.now() + 3600_000,
  } }) }, get: () => undefined }, { ...config, runsRoot: root }, { clientFactory: async () => fakeClient });
  const result = await tasks.status({ runId: 'ads-0000000000000010', attemptId: 'step_final-libtv-test', sessionId: 's' });
  assert.equal(result.status, 'succeeded');
  assert.equal(result.videoUrl, 'https://example.com/video.mp4');
  assert.equal(result.durationSec, 4.2);
});

test('LibTV submit recovers a node when generate_video times out', async () => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'libtv-timeout-'));
  const calls = [];
  const fakeClient = {
    callTool: async ({ name, arguments: args }) => {
      calls.push({ name, args });
      if (name === 'generate_video') throw new Error('request timed out');
      if (name === 'read_project') return { structuredContent: { nodes: [{ id: 'video-node-2', data: { name: 'LibTV ads-0000000000000011 step_final-libtv-test' } }] } };
      if (name === 'read_node') return { structuredContent: { node: { data: { taskInfo: { taskId: 'task-2' } } } } };
      throw new Error(`unexpected tool ${name}`);
    },
    close: async () => {},
  };
  const tasks = new LibtvTasks({ credentials: { readRecord: async () => ({ kind: 'grant', payload: {
    type: 'mcp-oauth-grant', tokens: { access_token: 'token' }, expiresAt: Date.now() + 3600_000,
  } }) }, get: () => undefined }, { ...config, runsRoot: root }, { clientFactory: async () => fakeClient });
  const identity = { runId: 'ads-0000000000000011', sessionId: 's', attemptId: 'step_final-libtv-test' };
  await tasks.prepare({ ...identity, prompt: 'test', settings: { ratio: '16:9', duration: 4, resolution: '1080p' } });
  const submitted = await tasks.submit(identity);
  assert.equal(submitted.nodeId, 'video-node-2');
  assert.equal(submitted.taskId, 'task-2');
  assert.equal(calls[0].name, 'generate_video');
  assert.equal(calls[1].name, 'read_project');
});
