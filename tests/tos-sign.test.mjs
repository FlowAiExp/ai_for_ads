import test from 'node:test';
import assert from 'node:assert/strict';
import { promises as fs } from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';
import { tosPresignGetUrl, VideoTasks } from '../dsh-plugin/video-tasks.mjs';

const sha256 = value => crypto.createHash('sha256').update(value).digest('hex');
const AK = 'AKLTtestkeytestkey';
const SK = 'sk-test-value-at-least-20-chars';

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

async function withAssetDir() {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'tos-sign-test-'));
  const bytes = Buffer.from('local-product-bytes-for-range-check-0123456789');
  const file = 'inputs/product-01.png';
  await fs.mkdir(path.join(dir, 'inputs'), { recursive: true });
  await fs.writeFile(path.join(dir, file), bytes);
  return { dir, asset: { assetId: 'product-01', file, sha256: sha256(bytes), bytes: bytes.length, mediaType: 'image/png', role: 'reference_image' } };
}

function makeTasks({ fetchImpl }) {
  const ctx = { credentials: { resolve: async ref => ({ value: ref === 'TOS_ACCESS_KEY_ID' ? AK : SK }) } };
  const config = {
    tosBucket: 'test-bucket', tosRegion: 'cn-beijing', tosEndpoint: 'https://tos.example.com',
    tosAkEnv: 'TOS_ACCESS_KEY_ID', tosSkEnv: 'TOS_SECRET_ACCESS_KEY',
  };
  const tasks = new VideoTasks(ctx, config, { credentials: async () => ({ value: 'unused' }), fetch: fetchImpl });
  tasks.cacheRoot = null; // assigned per test
  return tasks;
}

function directFetch(asset, { rangeStatus = 206 } = {}) {
  const calls = [];
  const fetchImpl = async (url, opts = {}) => {
    const method = opts.method || 'GET';
    calls.push(method + (opts.headers?.Range ? '+range' : ''));
    if (method === 'PUT') {
      assert.ok(opts.headers.authorization.startsWith('TOS4-HMAC-SHA256 Credential=' + AK), 'PUT must carry a TOS4 Authorization header');
      return { ok: true, status: 200, headers: { get: () => null }, text: async () => '' };
    }
    if (method === 'HEAD') {
      return { ok: true, status: 200, headers: { get: n => n === 'content-length' ? String(asset.bytes) : null } };
    }
    return { ok: rangeStatus === 206, status: rangeStatus,
      headers: { get: n => n === 'content-range' ? `bytes 0-1023/${asset.bytes}` : null },
      body: { cancel: async () => {} } };
  };
  return { fetchImpl, calls };
}

test('mediaURL uploads via signed PUT, verifies with HEAD, probes with a Range GET, never base64', async () => {
  const { dir, asset } = await withAssetDir();
  const { fetchImpl, calls } = directFetch(asset);
  const tasks = makeTasks({ fetchImpl });
  tasks.cacheRoot = await fs.mkdtemp(path.join(os.tmpdir(), 'tos-cache-'));
  const result = await tasks.mediaURL(asset, dir);
  assert.equal(result.transport, 'tos-signed-url');
  assert.match(result.url, /^https:\/\/test-bucket\.tos\.example\.com\//);
  assert.doesNotMatch(result.url, /^data:/);
  assert.equal(result.tos_uri, `tos://test-bucket/ai-for-ads/assets/${asset.sha256}/product-01.png`);
  assert.deepEqual(calls, ['PUT', 'HEAD', 'GET+range']);
});

test('mediaURL never reuses an object from another bucket or content namespace', async () => {
  for (const cachedBucket of ['old-bucket', 'test-bucket']) {
    const { dir, asset } = await withAssetDir();
    const { fetchImpl, calls } = directFetch(asset);
    const tasks = makeTasks({ fetchImpl });
    tasks.cacheRoot = await fs.mkdtemp(path.join(os.tmpdir(), 'tos-cache-'));
    try {
      const cachedKey = cachedBucket === 'test-bucket' ? 'outside-prefix/product.png' : `ai-for-ads/assets/${asset.sha256}/product.png`;
      await fs.writeFile(path.join(tasks.cacheRoot, 'index.json'), JSON.stringify({ objects: {
        [asset.sha256]: { tos_uri: `tos://${cachedBucket}/${cachedKey}` }
      } }));
      const result = await tasks.mediaURL(asset, dir);
      assert.ok(result.tos_uri.startsWith(`tos://test-bucket/ai-for-ads/assets/${asset.sha256}/`));
      assert.deepEqual(calls, ['PUT', 'HEAD', 'GET+range']);
    } finally {
      await fs.rm(dir, { recursive: true, force: true });
      await fs.rm(tasks.cacheRoot, { recursive: true, force: true });
    }
  }
});

test('mediaURL fails loudly when the signed URL is not anonymously readable (no base64 fallback)', async () => {
  const { dir, asset } = await withAssetDir();
  const { fetchImpl } = directFetch(asset, { rangeStatus: 403 });
  const tasks = makeTasks({ fetchImpl });
  tasks.cacheRoot = await fs.mkdtemp(path.join(os.tmpdir(), 'tos-cache-'));
  await assert.rejects(() => tasks.mediaURL(asset, dir), /not anonymously readable|refusing to submit/);
});

test('mediaURL surfaces TOS error codes from failed object requests', async () => {
  const { dir, asset } = await withAssetDir();
  const fetchImpl = async (url, opts = {}) => {
    if ((opts.method || 'GET') === 'PUT') {
      return { ok: false, status: 403, headers: { get: () => null },
        text: async () => '<Error><Code>AccessDenied</Code><Message>no permission</Message></Error>' };
    }
    throw new Error('unexpected call');
  };
  const tasks = makeTasks({ fetchImpl });
  tasks.cacheRoot = await fs.mkdtemp(path.join(os.tmpdir(), 'tos-cache-'));
  await assert.rejects(() => tasks.mediaURL(asset, dir), /TOS PUT .* HTTP 403 AccessDenied: no permission/);
});

test('mediaURL refuses to run without a configured bucket instead of inlining base64', async () => {
  const { dir, asset } = await withAssetDir();
  const tasks = makeTasks({ fetchImpl: async () => { throw new Error('should not fetch'); } });
  tasks.config = {};
  await assert.rejects(() => tasks.mediaURL(asset, dir), /tosBucket is not configured/);
});

test('tosSignerCredentials reports missing DSH credential refs clearly', async () => {
  const ctx = { credentials: { resolve: async () => ({ value: '' }) } };
  const tasks = new VideoTasks(ctx, {}, { credentials: async () => ({ value: 'unused' }) });
  tasks.config = { tosAkEnv: 'TOS_ACCESS_KEY_ID', tosSkEnv: 'TOS_SECRET_ACCESS_KEY' };
  await assert.rejects(() => tasks.tosSignerCredentials(), /TOS signer credentials are not configured/);
});
