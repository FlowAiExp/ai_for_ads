import test from 'node:test';
import assert from 'node:assert/strict';
import { promises as fs } from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';
import { tosPresignGetUrl, VideoTasks } from '../dsh-plugin/video-tasks.mjs';

const sha256 = value => crypto.createHash('sha256').update(value).digest('hex');

test('tosPresignGetUrl reproduces the official TOS documentation test vector', () => {
  const url = tosPresignGetUrl({
    ak: 'testAK', sk: 'testSK', bucket: 'examplebucket', key: 'exampleobject',
    region: 'cn-beijing', endpoint: 'https://tos-cn-beijing.volces.com',
    expires: 86400, now: new Date('2022-01-01T00:00:00Z'),
  });
  assert.equal(url,
    'https://examplebucket.tos-cn-beijing.volces.com/exampleobject' +
    '?X-Tos-Algorithm=TOS4-HMAC-SHA256' +
    '&X-Tos-Credential=testAK%2F20220101%2Fcn-beijing%2Ftos%2Frequest' +
    '&X-Tos-Date=20220101T000000Z' +
    '&X-Tos-Expires=86400' +
    '&X-Tos-SignedHeaders=host' +
    '&X-Tos-Signature=353aa55583eceb222aad4bdcb70d4045a202a4af9a3096f25a656b82c8ec2f56');
});

function makeTasks({ fetchImpl, credentials } = {}) {
  const ctx = { credentials: { resolve: async ref => ({ value: (credentials || {})[ref] || '' }) } };
  return new VideoTasks(ctx, {}, { credentials: async () => ({ value: 'unused' }), fetch: fetchImpl });
}

async function withAssetDir() {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'tos-sign-test-'));
  const bytes = Buffer.from('local-product-bytes');
  const file = 'inputs/product-01.png';
  await fs.mkdir(path.join(dir, 'inputs'), { recursive: true });
  await fs.writeFile(path.join(dir, file), bytes);
  return { dir, asset: { assetId: 'product-01', file, sha256: sha256(bytes), bytes: bytes.length, mediaType: 'image/png', role: 'reference_image' } };
}

test('mediaURL fails loudly when the signed URL is not anonymously readable (no base64 fallback)', async () => {
  const { dir, asset } = await withAssetDir();
  const tasks = makeTasks({
    credentials: { TOS_ACCESS_KEY_ID: 'AKLTtestkeytestkey', TOS_SECRET_ACCESS_KEY: 'sk-test-value-at-least-20-chars' },
    fetchImpl: async () => ({ ok: false, status: 403, body: { cancel: async () => {} } }),
  });
  tasks.config = {
    tosBucket: 'test-bucket', tosRegion: 'cn-beijing', tosEndpoint: 'https://tos.example.com',
    tosAkEnv: 'TOS_ACCESS_KEY_ID', tosSkEnv: 'TOS_SECRET_ACCESS_KEY',
  };
  tasks.cacheRoot = await fs.mkdtemp(path.join(os.tmpdir(), 'tos-cache-'));
  tasks.tos = async args => {
    if (args[0] === 'cp') return { success: true };
    if (args[0] === 'stat') return { success: true, data: { headers: { 'content-length': String(asset.bytes) } } };
    throw new Error('unexpected TOS call: ' + args[0]);
  };
  await assert.rejects(() => tasks.mediaURL(asset, dir), /not anonymously readable|refusing to submit/);
});

test('mediaURL returns a presigned URL through the happy path and never a data URL', async () => {
  const { dir, asset } = await withAssetDir();
  const tasks = makeTasks({
    credentials: { TOS_ACCESS_KEY_ID: 'AKLTtestkeytestkey', TOS_SECRET_ACCESS_KEY: 'sk-test-value-at-least-20-chars' },
    fetchImpl: async () => ({ ok: true, arrayBuffer: async () => (await fs.readFile(path.join(dir, asset.file))).buffer }),
  });
  tasks.config = {
    tosBucket: 'test-bucket', tosRegion: 'cn-beijing', tosEndpoint: 'https://tos.example.com',
    tosAkEnv: 'TOS_ACCESS_KEY_ID', tosSkEnv: 'TOS_SECRET_ACCESS_KEY',
  };
  tasks.cacheRoot = await fs.mkdtemp(path.join(os.tmpdir(), 'tos-cache-'));
  tasks.tos = async args => {
    if (args[0] === 'cp') return { success: true };
    if (args[0] === 'stat') return { success: true, data: { headers: { 'content-length': String(asset.bytes) } } };
    throw new Error('unexpected TOS call: ' + args[0]);
  };
  const result = await tasks.mediaURL(asset, dir);
  assert.equal(result.transport, 'tos-signed-url');
  assert.match(result.url, /^https:\/\/test-bucket\.tos\.example\.com\//);
  assert.doesNotMatch(result.url, /^data:/);
  assert.match(result.tos_uri, /^tos:\/\/test-bucket\//);
});

test('mediaURL refuses to run without a configured bucket instead of inlining base64', async () => {
  const { dir, asset } = await withAssetDir();
  const tasks = makeTasks();
  tasks.config = {};
  await assert.rejects(() => tasks.mediaURL(asset, dir), /tosBucket is not configured/);
});

test('tosSignerCredentials reports missing DSH credential refs clearly', async () => {
  const tasks = makeTasks({ credentials: {} });
  tasks.config = { tosAkEnv: 'TOS_ACCESS_KEY_ID', tosSkEnv: 'TOS_SECRET_ACCESS_KEY' };
  await assert.rejects(() => tasks.tosSignerCredentials(), /TOS signer credentials are not configured/);
});
