import { promises as fs } from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import { createHash, createHmac } from 'node:crypto';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { fileURLToPath } from 'node:url';
const exec = promisify(execFile);
const sha = value => createHash('sha256').update(value).digest('hex');
const homePath = value => path.resolve(value.replace(/^~(?=\/|$)/, os.homedir()));
const TERMINAL = new Set(['succeeded', 'failed', 'cancelled', 'expired']);
const BODY_LIMIT = 64 * 1024 * 1024;
function requireValue(test, message) { if (!test) throw new Error(message); }
async function readJSON(file) { return JSON.parse(await fs.readFile(file, 'utf8')); }
async function exists(file) { try { await fs.access(file); return true; } catch { return false; } }
async function save(file, value) {
  await fs.mkdir(path.dirname(file), { recursive: true, mode: 0o700 });
  const temp = `${file}.${process.pid}.${Math.random().toString(16).slice(2)}.tmp`;
  await fs.writeFile(temp, JSON.stringify(value, null, 2) + '\n', { mode: 0o600 });
  await fs.rename(temp, file);
}
function publicError(error, key = '') {
  let message = String(error?.message || error).slice(0, 1500);
  if (key) message = message.split(key).join('[credential]');
  return message.replace(/https?:\/\/[^\s"<>]+/g, '[url]');
}
// ---- TOS4 signing shared by presigned GET URLs and direct object requests ----
const encodeRfc3986 = value => encodeURIComponent(value)
  .replace(/[!'()*]/g, c => '%' + c.charCodeAt(0).toString(16).toUpperCase());
const amzDateOf = (now = new Date()) => now.toISOString().replace(/[-:]/g, '').replace(/\.\d{3}Z$/, 'Z');
const tosHostOf = (bucket, endpoint) =>
  `${bucket}.${String(endpoint).replace(/^https?:\/\//, '').replace(/\/$/, '')}`;
const tosCanonicalUri = key => '/' + key.split('/').map(encodeRfc3986).join('/');
const tosSigningKey = (sk, dateStamp, region) => {
  const hmac = (keyBuffer, value) => createHmac('sha256', keyBuffer).update(value).digest();
  return hmac(hmac(hmac(hmac(Buffer.from(sk, 'utf8'), dateStamp), region), 'tos'), 'request');
};
// TOS presigned GET URL, signed locally with the configured TOS signing key.
// Format verified against the official TOS test vector (docs 6427/129226):
// X-Tos-SignedHeaders=host only, so any holder of the URL can GET it without
// extra headers — which is what Seedance reference URLs require.
export function tosPresignGetUrl({ ak, sk, bucket, key, region, endpoint, expires = 3600, now = new Date() }) {
  requireValue(typeof ak === 'string' && ak && typeof sk === 'string' && sk, 'TOS signer credentials are required');
  requireValue(typeof bucket === 'string' && bucket && typeof key === 'string' && key, 'TOS bucket and key are required');
  requireValue(typeof region === 'string' && region, 'TOS region is required');
  const host = tosHostOf(bucket, endpoint);
  const amzDate = amzDateOf(now);
  const dateStamp = amzDate.slice(0, 8);
  const canonicalQuery = [
    ['X-Tos-Algorithm', 'TOS4-HMAC-SHA256'],
    ['X-Tos-Credential', `${ak}/${dateStamp}/${region}/tos/request`],
    ['X-Tos-Date', amzDate],
    ['X-Tos-Expires', String(expires)],
    ['X-Tos-SignedHeaders', 'host'],
  ].map(([name, value]) => `${name}=${encodeRfc3986(value)}`).join('&');
  const canonicalRequest = `GET\n${tosCanonicalUri(key)}\n${canonicalQuery}\nhost:${host}\n\nhost\nUNSIGNED-PAYLOAD`;
  const stringToSign = `TOS4-HMAC-SHA256\n${amzDate}\n${dateStamp}/${region}/tos/request\n${sha(Buffer.from(canonicalRequest))}`;
  const signature = createHmac('sha256', tosSigningKey(sk, dateStamp, region)).update(stringToSign).digest('hex');
  return `https://${host}${tosCanonicalUri(key)}?${canonicalQuery}&X-Tos-Signature=${signature}`;
}
export class VideoTasks {
  constructor(ctx, config = {}, deps = {}) {
    this.ctx = ctx;
    this.config = config;
    const dshHome = homePath(process.env.DSH_HOME || '~/.dsh');
    this.root = homePath(config.runsRoot || path.join(dshHome, 'ads-video/runs'));
    this.cacheRoot = homePath(config.assetCacheRoot || path.join(dshHome, 'ads-video/assets'));
    this.skillsRoot = homePath(config.skillRoot || path.join(dshHome, 'skills'));
    this.fetch = deps.fetch || globalThis.fetch;
    this.resolveCredentials = deps.credentials || (() => this.credentials());
    this.locks = new Map();
  }
  async credentials() {
    // Read only the already-configured route; resolve the reference inside DSH.
    const entry = this.ctx.configEditor.entries().find(e => e.options.id === 'llm-pi-ai' || /(?:^|\/)dsh-llm-pi-ai$/.test(e.options.name));
    const route = entry?.options.config?.providers?.[this.config.provider || 'volcengine-ark'];
    requireValue(route, 'DSH provider volcengine-ark is not configured');
    requireValue(typeof route.apiKeyEnv === 'string' && /^[A-Za-z_][A-Za-z0-9_]*$/.test(route.apiKeyEnv), 'DSH provider must name an apiKeyEnv credential reference');
    const base = new URL(route.baseURL || 'https://ark.cn-beijing.volces.com/api/v3');
    requireValue(base.protocol === 'https:' && !base.username && !base.password && !base.search && !base.hash, 'Invalid configured provider base URL');
    const hit = await this.ctx.credentials.resolve(route.apiKeyEnv);
    requireValue(hit?.value?.trim() && !/[\r\n]/.test(hit.value), 'DSH provider credential is not configured');
    return { key: hit.value.trim(), base: base.href.replace(/\/$/, ''), ref: route.apiKeyEnv };
  }
  async tosSignerCredentials() {
    const akRef = this.config.tosAkEnv || 'TOS_ACCESS_KEY_ID';
    const skRef = this.config.tosSkEnv || 'TOS_SECRET_ACCESS_KEY';
    const ak = ((await this.ctx.credentials.resolve(akRef))?.value || '').trim();
    const sk = ((await this.ctx.credentials.resolve(skRef))?.value || '').trim();
    requireValue(/^AKLT[A-Za-z0-9]+$/.test(ak) && sk.length >= 20 && !/[\r\n]/.test(sk),
      `TOS signer credentials are not configured (refs ${akRef}/${skRef})`);
    return { ak, sk };
  }
  async health() {
    const credential = await this.resolveCredentials();
    let tosSignerConfigured = false;
    try { await this.tosSignerCredentials(); tosSignerConfigured = true; } catch { /* reported as false */ }
    return { version: '0.4.4', matchingReferences: true, preparationReselection: true, manualReconciliation: true, credentialSource: 'dsh-provider', provider: this.config.provider || 'volcengine-ark', credentialConfigured: true,
      credentialRef: credential.ref, model: this.config.videoModel || 'doubao-seedance-2-0-fast-260128', runsRoot: this.root,
      skillRoot: this.skillsRoot, assetCacheRoot: this.cacheRoot, tosConfigured: Boolean(this.config.tosBucket),
      tosBucket: this.config.tosBucket || null,
      tosSignerConfigured, bodyLimitBytes: BODY_LIMIT,
      // Installed asset identifiers only, so a client can reject an unavailable
      // selection before spending four model stages; no paths, bytes or media.
      skillAssets: await this.installedAssetIds() };
  }
  async installedAssetIds() {
    const result = {};
    for (const skill of ['ecommerce-hosts', 'ecommerce-locations']) {
      try {
        const base = await fs.realpath(path.join(this.skillsRoot, skill));
        const manifest = await readJSON(path.join(base, 'assets.json'));
        result[skill] = Object.keys(manifest.assets || {}).sort();
      } catch { result[skill] = []; }
    }
    return result;
  }
  location(args) {
    requireValue(/^ads-[a-f0-9]{16}$/.test(args?.runId || ''), 'Invalid runId');
    requireValue(/^(?:step0|step_final)-[a-z0-9-]{1,80}$/.test(args?.attemptId || ''), 'Invalid attemptId');
    requireValue(typeof args.sessionId === 'string' && args.sessionId.length > 0 && args.sessionId.length < 200, 'Missing sessionId');
    return path.join(this.root, args.runId, 'attempts', args.attemptId, 'server');
  }
  async bind(args) {
    const dir = this.location(args);
    const found = await this.ctx.sessionController.resolveAgent(args.sessionId);
    requireValue(found && !('error' in found), 'DSH session not found');
    const runState = path.join(this.root, args.runId, 'state.json');
    if (await exists(runState)) requireValue((await readJSON(runState)).session_id === args.sessionId, 'Run/session mismatch');
    const identity = path.join(dir, 'identity.json');
    if (await exists(identity)) {
      const old = await readJSON(identity);
      requireValue(old.sessionId === args.sessionId && old.runId === args.runId, 'Video task identity mismatch');
    } else await save(identity, { runId: args.runId, sessionId: args.sessionId, attemptId: args.attemptId });
    return dir;
  }
  async exclusive(args, fn) {
    const key = this.location(args);
    requireValue(!this.locks.has(key), 'Video task is busy; query the same attempt later');
    this.locks.set(key, true);
    try { return await fn(await this.bind(args)); } finally { this.locks.delete(key); }
  }
  async upload(args) {
    return this.exclusive(args, async dir => {
      requireValue(/^(?:product|matching|generated)-\d{2}$/.test(args.assetId || ''), 'Invalid image asset id');
      requireValue(['image/png', 'image/jpeg', 'image/webp'].includes(args.mediaType), 'Unsupported product image format');
      requireValue(Number.isSafeInteger(args.total) && args.total > 0 && args.total < 30 * 1024 * 1024, 'Product image must be smaller than 30 MiB');
      requireValue(Number.isSafeInteger(args.offset) && args.offset >= 0 && args.offset < args.total, 'Invalid upload offset');
      requireValue(/^[a-f0-9]{64}$/.test(args.sha256 || '') && typeof args.data === 'string' && args.data.length <= 512 * 1024, 'Invalid upload chunk');
      const chunk = Buffer.from(args.data, 'base64');
      requireValue(chunk.length && chunk.toString('base64') === args.data && args.offset + chunk.length <= args.total, 'Invalid base64 upload');
      const input = path.join(dir, 'inputs'); await fs.mkdir(input, { recursive: true, mode: 0o700 });
      const metaFile = path.join(input, `${args.assetId}.json`);
      if (await exists(metaFile)) {
        const old = await readJSON(metaFile); requireValue(old.sha256 === args.sha256 && old.bytes === args.total, 'Uploaded asset is immutable');
        return { complete: true, received: old.bytes, sha256: old.sha256 };
      }
      const part = path.join(input, `${args.assetId}.upload`);
      const intent = path.join(input, `${args.assetId}.intent.json`);
      const descriptor = { sha256: args.sha256, bytes: args.total, mediaType: args.mediaType };
      if (await exists(intent)) requireValue(JSON.stringify(await readJSON(intent)) === JSON.stringify(descriptor), 'Upload identity changed');
      else await save(intent, descriptor);
      const size = await exists(part) ? (await fs.stat(part)).size : 0;
      if (size > args.offset) {
        const data = await fs.readFile(part);
        requireValue(size >= args.offset + chunk.length && data.subarray(args.offset, args.offset + chunk.length).equals(chunk), 'Upload chunk conflicts');
      } else {
        requireValue(size === args.offset, `Upload offset must be ${size}`);
        await fs.appendFile(part, chunk, { mode: 0o600 });
      }
      const received = (await fs.stat(part)).size;
      if (received === args.total) {
        requireValue(sha(await fs.readFile(part)) === args.sha256, 'Uploaded product checksum mismatch');
        const filename = `${args.assetId}${args.mediaType === 'image/jpeg' ? '.jpg' : args.mediaType === 'image/webp' ? '.webp' : '.png'}`;
        await fs.rename(part, path.join(input, filename));
        await save(metaFile, { ...descriptor, assetId: args.assetId, file: `inputs/${filename}`, role: 'reference_image', source: 'client-upload' });
      }
      return { complete: received === args.total, received, sha256: args.sha256 };
    });
  }
  async maskFaces(args) {
    return this.exclusive(args, async dir => {
      requireValue(args.attemptId.startsWith('step0-'), 'Face processing belongs to step0');
      requireValue(/^(?:product|matching)-\d{2}$/.test(args.assetId || ''), 'Invalid image ID');
      requireValue(Array.isArray(args.faces) && args.faces.length > 0 && args.faces.length <= 20 &&
        args.faces.every(box => Array.isArray(box) && box.length === 4 && box.every(n => Number.isInteger(n) && n >= 0 && n <= 1000) && box[0] < box[2] && box[1] < box[3]), 'Invalid normalized face boxes');
      const source = await readJSON(path.join(dir, 'inputs', `${args.assetId}.json`));
      const target = path.join(dir, 'processed', `${args.assetId}.png`);
      await fs.mkdir(path.dirname(target), { recursive: true, mode: 0o700 });
      if (!(await exists(target))) {
        const script = path.join(path.dirname(fileURLToPath(import.meta.url)), 'mask-faces.py');
        await exec('python3', [script, path.join(dir, source.file), target, JSON.stringify(args.faces)], { timeout: 60000, maxBuffer: 1024 * 1024 });
      }
      const bytes = await fs.readFile(target);
      const result = { assetId: args.assetId, faces: args.faces, sha256: sha(bytes), bytes: bytes.length, file: `processed/${args.assetId}.png` };
      const record = path.join(dir, 'processed', `${args.assetId}.json`);
      if (await exists(record)) requireValue(JSON.stringify(await readJSON(record)) === JSON.stringify(result), 'Face processing result changed');
      else await save(record, result);
      return result;
    });
  }
  async readMaskedImage(args) {
    const dir = await this.bind(args);
    requireValue(args.attemptId.startsWith('step0-') && /^(?:product|matching)-\d{2}$/.test(args.assetId || ''), 'Invalid face processing identity');
    const result = await readJSON(path.join(dir, 'processed', `${args.assetId}.json`));
    requireValue(Number.isSafeInteger(args.offset) && args.offset >= 0 && args.offset <= result.bytes, 'Invalid read offset');
    const handle = await fs.open(path.join(dir, result.file), 'r');
    try {
      const buffer = Buffer.alloc(Math.min(256 * 1024, result.bytes - args.offset));
      const { bytesRead } = await handle.read(buffer, 0, buffer.length, args.offset);
      return { offset: args.offset, total: result.bytes, data: buffer.subarray(0, bytesRead).toString('base64'), sha256: result.sha256 };
    } finally { await handle.close(); }
  }
  async skillAsset(skill, assetId, dir, label, role) {
    // Installed server skill root is intentional: do not let client paths choose a repository override.
    const base = await fs.realpath(path.join(this.skillsRoot, skill));
    const manifest = await readJSON(path.join(base, 'assets.json'));
    const asset = manifest.assets?.[assetId]; requireValue(asset, `Missing installed skill asset: ${assetId}`);
    const extension = path.extname(asset.file || '').toLowerCase();
    const mediaType = { '.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.webp': 'image/webp', '.wav': 'audio/wav', '.mp3': 'audio/mpeg' }[extension];
    requireValue(mediaType && (role === 'reference_image' ? mediaType.startsWith('image/') : mediaType.startsWith('audio/')), 'Unsupported skill media');
    const limit = (role === 'reference_audio' ? 15 : 30) * 1024 * 1024;
    const source = await this.installedSkillFile(base, asset.file, assetId);
    if (source) {
      const bytes = await fs.readFile(source);
      requireValue(!asset.sha256 || asset.sha256 === sha(bytes), `Installed skill asset checksum mismatch: ${assetId}`);
      requireValue(bytes.length < limit, 'Skill asset exceeds media size limit');
      const file = `inputs/${label}${extension}`; await fs.mkdir(path.join(dir, 'inputs'), { recursive: true, mode: 0o700 });
      await fs.writeFile(path.join(dir, file), bytes, { mode: 0o600 });
      return { assetId, file, sha256: sha(bytes), bytes: bytes.length, mediaType, role, source: 'dsh-installed-skill', skill, sourcePath: source,
        ...(asset.kind ? { kind: asset.kind } : {}), declaredHashMatches: true };
    }
    // Media bytes are not committed; a clone without the local copy resolves the
    // content-addressed object recorded in the manifest instead.
    requireValue(typeof asset.tos_key === 'string' && asset.tos_key, `Skill asset has no local copy and no tos_key: ${assetId}`);
    requireValue(/^[0-9a-f]{64}$/.test(String(asset.sha256 || '')), `Skill asset has no sha256 to bind its TOS object: ${assetId}`);
    requireValue(Number.isInteger(asset.bytes) && asset.bytes > 0 && asset.bytes < limit, 'Skill asset exceeds media size limit');
    const bucket = this.tosBucket();
    const stored = (await this.tosHead(bucket, asset.tos_key)).contentLength;
    requireValue(stored === asset.bytes, `TOS object size differs from manifest: ${assetId} (${stored} != ${asset.bytes})`);
    return { assetId, file: null, tos_key: asset.tos_key, sha256: asset.sha256, bytes: asset.bytes, mediaType, role, source: 'tos-object', skill,
      sourcePath: `tos://${bucket}/${asset.tos_key}`, ...(asset.kind ? { kind: asset.kind } : {}), declaredHashMatches: true };
  }
  // Local copy is optional: a manifest that ships without media still resolves.
  async installedSkillFile(base, relative, assetId) {
    if (!relative) return null;
    const candidate = path.resolve(base, relative);
    requireValue(candidate.startsWith(base + path.sep), 'Skill asset escapes installed skill root');
    try { const real = await fs.realpath(candidate); return real.startsWith(base + path.sep) ? real : null; }
    catch (error) { if (error?.code === 'ENOENT') return null; throw new Error(`Cannot read installed skill asset ${assetId}: ${error.message}`); }
  }
  tosBucket() {
    requireValue(this.config.tosBucket, 'tosBucket is not configured; inline-base64 transport was removed');
    requireValue(/^[a-z0-9][a-z0-9-]{1,61}[a-z0-9]$/.test(this.config.tosBucket), 'Invalid server TOS bucket');
    return this.config.tosBucket;
  }
  settings(input) {
    requireValue(input && ['16:9', '4:3', '1:1', '3:4', '9:16', '21:9'].includes(input.ratio), 'Invalid video ratio');
    requireValue(['480p', '720p'].includes(input.resolution) && Number.isInteger(input.duration) && input.duration >= 4 && input.duration <= 15 && typeof input.generate_audio === 'boolean', 'Invalid Seedance Fast settings');
    return { ratio: input.ratio, resolution: input.resolution, duration: input.duration, generate_audio: input.generate_audio };
  }
  async prepare(args) {
    return this.exclusive(args, async dir => {
      const stateFile = path.join(dir, 'task.json');
      requireValue(typeof args.director === 'string' && args.director.trim() && Buffer.byteLength(args.director) < 512 * 1024, 'Missing or oversized director script');
      requireValue(typeof args.userPrompt === 'string' && args.userPrompt.trim() && Buffer.byteLength(args.userPrompt) < 128 * 1024, 'Missing or oversized user prompt');
      requireValue(Array.isArray(args.creativeAssets) && args.creativeAssets.length >= 1 && args.creativeAssets.length <= 3, 'Missing creative asset selection');
      requireValue(args.creativeAssets.every(x => x && ['ecommerce-hosts', 'ecommerce-locations'].includes(x.skill) &&
        /^[ZPC]\d{3}(?:-[A-Z]\d{3})?-(?:look-image|voice-audio|room-image)$/.test(x.assetId) &&
        ['host', 'voice', 'room'].includes(x.label) && ['reference_image', 'reference_audio'].includes(x.role)), 'Invalid creative asset selection');
      requireValue(new Set(args.creativeAssets.map(x => x.label)).size === args.creativeAssets.length &&
        args.creativeAssets.some(x => x.label === 'room'), 'Duplicate or missing creative asset role');
      requireValue(Array.isArray(args.products) && args.products.length > 0 && args.products.length <= 7 && new Set(args.products).size === args.products.length && args.products.every(x => /^product-\d{2}$/.test(x)), 'Select 1-7 distinct uploaded product images');
      const matching = args.matching === undefined ? [] : args.matching;
      requireValue(Array.isArray(matching) && matching.length <= 8 && matching.every(x => x &&
        Object.keys(x).sort().join(',') === 'assetId,说明' && /^(?:matching|generated)-\d{2}$/.test(x.assetId) &&
        typeof x.说明 === 'string' && x.说明.trim() && Buffer.byteLength(x.说明) <= 64 * 1024) &&
        new Set(matching.map(x => x.assetId)).size === matching.length, 'Invalid matching reference selection');
      requireValue(args.creativeAssets.filter(x => x.role === 'reference_image').length + args.products.length + matching.length <= 9,
        'Reference images exceed the model limit of 9');
      const settings = this.settings(args.settings);
      const requestHash = sha(JSON.stringify({ director: args.director, userPrompt: args.userPrompt, products: args.products, creativeAssets: args.creativeAssets, settings,
        ...(matching.length ? { matching } : {}) }));
      if (await exists(stateFile)) {
        const state = await readJSON(stateFile); requireValue(state.requestHash === requestHash, 'Attempt already prepared with different inputs');
        return this.view(state);
      }
      const creative = [];
      for (const item of args.creativeAssets) creative.push({ ...(await this.skillAsset(item.skill, item.assetId, dir, item.label, item.role)), label: item.label, role: item.role });
      const assets = creative.filter(x => x.label === 'host');
      for (const id of args.products) {
        const asset = await readJSON(path.join(dir, 'inputs', `${id}.json`));
        requireValue(sha(await fs.readFile(path.join(dir, asset.file))) === asset.sha256, 'Product snapshot checksum mismatch'); assets.push(asset);
      }
      assets.push(...creative.filter(x => x.label === 'room'));
      for (const item of matching) {
        const asset = await readJSON(path.join(dir, 'inputs', `${item.assetId}.json`));
        requireValue(sha(await fs.readFile(path.join(dir, asset.file))) === asset.sha256, 'Matching snapshot checksum mismatch');
        assets.push({ ...asset, label: 'matching', description: item.说明 });
      }
      assets.push(...creative.filter(x => x.role !== 'reference_image'));
      const text = `【完整导演稿；本片创作依据】\n\n${args.director}\n\n【本次用户生成要求】\n\n${args.userPrompt}`;
      await fs.writeFile(path.join(dir, 'system.md'), args.director, { mode: 0o600 });
      await fs.writeFile(path.join(dir, 'user-prompt.txt'), args.userPrompt, { mode: 0o600 });
      await fs.writeFile(path.join(dir, 'prompt.txt'), text, { mode: 0o600 });
      await save(path.join(dir, 'assets.json'), assets);
      const state = { runId: args.runId, sessionId: args.sessionId, attemptId: args.attemptId, requestHash, status: 'prepared',
        provider: this.config.provider || 'volcengine-ark', model: this.config.videoModel || 'doubao-seedance-2-0-fast-260128',
        settings, creativeAssets: args.creativeAssets, matching, assets, createdAt: new Date().toISOString(), credentialSource: 'dsh-provider' };
      await this.resolveCredentials(); // Check DSH credentials before any provider generation call.
      await save(stateFile, state); return this.view(state);
    });
  }
  view(state) {
    return { ...state, serverManaged: true, ...(state.status === 'succeeded' ? { videoAvailable: Boolean(state.videoFile) } : {}) };
  }
  // Direct TOS object access with the same signing key as the presigned URLs.
  // Replaces the former `ve-tos-cli` subprocess (unified login could expire and
  // its errors were opaque). TOS error bodies are XML; surface Code/Message.
  async tosSignedRequest(method, { bucket, key, body = null, contentType }) {
    const { ak, sk } = await this.tosSignerCredentials();
    const region = this.config.tosRegion || 'cn-beijing';
    const host = tosHostOf(bucket, this.config.tosEndpoint || 'https://tos-cn-beijing.volces.com');
    const amzDate = amzDateOf();
    const dateStamp = amzDate.slice(0, 8);
    const payloadHash = body === null ? sha(Buffer.alloc(0)) : sha(body);
    const signedNames = ['host', 'x-tos-content-sha256', 'x-tos-date'];
    const headerValues = { host, 'x-tos-content-sha256': payloadHash, 'x-tos-date': amzDate };
    const canonicalHeaders = signedNames.map(name => `${name}:${headerValues[name]}\n`).join('');
    const canonicalRequest = `${method}\n${tosCanonicalUri(key)}\n\n${canonicalHeaders}\n${signedNames.join(';')}\n${payloadHash}`;
    const stringToSign = `TOS4-HMAC-SHA256\n${amzDate}\n${dateStamp}/${region}/tos/request\n${sha(Buffer.from(canonicalRequest))}`;
    const signature = createHmac('sha256', tosSigningKey(sk, dateStamp, region)).update(stringToSign).digest('hex');
    const response = await this.fetch(`https://${host}${tosCanonicalUri(key)}`, {
      method, redirect: 'error', signal: AbortSignal.timeout(240000),
      headers: {
        'x-tos-date': amzDate,
        'x-tos-content-sha256': payloadHash,
        ...(contentType ? { 'content-type': contentType } : {}),
        authorization: `TOS4-HMAC-SHA256 Credential=${ak}/${dateStamp}/${region}/tos/request, SignedHeaders=${signedNames.join(';')}, Signature=${signature}`,
      },
      ...(body === null ? {} : { body: new Uint8Array(body) }),
    });
    if (!response.ok) {
      const text = await response.text().catch(() => '');
      const code = (text.match(/<Code>([^<]+)<\/Code>/) || [])[1] || 'Unknown';
      const message = (text.match(/<Message>([^<]*)<\/Message>/) || [])[1] || '';
      throw new Error(`TOS ${method} ${key} failed: HTTP ${response.status} ${code}${message ? ': ' + message.slice(0, 160) : ''}`);
    }
    return response;
  }
  async tosHead(bucket, key) {
    const response = await this.tosSignedRequest('HEAD', { bucket, key });
    const contentLength = Number(response.headers.get('content-length'));
    requireValue(Number.isFinite(contentLength) && contentLength >= 0, 'TOS HEAD returned no content-length');
    return { contentLength };
  }
  async tosPut(bucket, key, bytes, mediaType) {
    await this.tosSignedRequest('PUT', { bucket, key, body: bytes, contentType: mediaType });
  }
  async mediaURL(asset, dir) {
    const bucket = this.tosBucket();
    const expected = Number(asset.bytes);
    requireValue(Number.isInteger(expected) && expected > 0, 'Media asset has no byte size to verify');
    let uri;
    if (asset.file) {
      const bytes = await fs.readFile(path.join(dir, asset.file));
      requireValue(sha(bytes) === asset.sha256, 'Prepared media snapshot changed');
      requireValue(bytes.length === expected, 'Prepared media snapshot size changed');
      const key = `ai-for-ads/assets/${asset.sha256}/${path.basename(asset.file)}`;
      await fs.mkdir(this.cacheRoot, { recursive: true, mode: 0o700 });
      const indexFile = path.join(this.cacheRoot, 'index.json');
      const index = await exists(indexFile) ? await readJSON(indexFile) : { schema_version: 1, objects: {} };
      let cached = index.objects?.[asset.sha256]?.tos_uri;
      uri = cached;
      if (uri) {
        // Reuse the object only when it still exists with the expected length.
        const m = uri.match(/^tos:\/\/([^/]+)\/(.+)$/);
        try { uri = m && m[1] === bucket && m[2].startsWith(`ai-for-ads/assets/${asset.sha256}/`) &&
          (await this.tosHead(m[1], m[2])).contentLength === bytes.length ? uri : undefined; }
        catch { uri = undefined; }
      }
      if (!uri) {
        uri = `tos://${bucket}/${key}`;
        await this.tosPut(bucket, key, bytes, asset.mediaType);
        requireValue((await this.tosHead(bucket, key)).contentLength === bytes.length, 'TOS upload size mismatch');
        // Each object also has an immutable sidecar; index is a best-effort merged navigation cache.
        await save(path.join(this.cacheRoot, `${asset.sha256}.json`), { sha256: asset.sha256, bytes: bytes.length, tos_uri: uri });
        const latest = await exists(indexFile) ? await readJSON(indexFile) : { schema_version: 1, objects: {} };
        latest.objects ||= {}; latest.objects[asset.sha256] = { sha256: asset.sha256, bytes: bytes.length, tos_uri: uri }; await save(indexFile, latest);
      }
    } else {
      // No local bytes were snapshotted: bind the object the manifest points at.
      requireValue(typeof asset.tos_key === 'string' && asset.tos_key, 'Asset has neither a local file nor a tos_key');
      uri = `tos://${bucket}/${asset.tos_key}`;
      requireValue((await this.tosHead(bucket, asset.tos_key)).contentLength === expected, 'TOS object length mismatch');
    }
    const key = uri.match(/^tos:\/\/[^/]+\/(.+)$/)[1];
    const { ak, sk } = await this.tosSignerCredentials();
    const url = tosPresignGetUrl({
      ak, sk, bucket, key,
      region: this.config.tosRegion || 'cn-beijing',
      endpoint: this.config.tosEndpoint || 'https://tos-cn-beijing.volces.com',
      // Long enough to survive provider queueing; the URL is signed per submission,
      // never stored, so a longer window costs nothing.
      expires: 86400,
    });
    // Anonymous readability probe with a tiny Range request instead of a full
    // download: the object is content-addressed and its length was just
    // verified, so a 206 with the right total is sufficient evidence.
    const response = await this.fetch(url, {
      headers: { Range: 'bytes=0-1023' }, signal: AbortSignal.timeout(45000), redirect: 'error',
    });
    if (!response.ok) {
      await response.body?.cancel().catch?.(() => {});
      throw new Error(`Signed TOS URL is not anonymously readable (HTTP ${response.status}); refusing to submit instead of falling back to inline base64`);
    }
    const contentRange = response.headers.get('content-range') || '';
    const total = Number(contentRange.split('/')[1]) || Number(response.headers.get('content-length'));
    await response.body?.cancel().catch?.(() => {});
    requireValue(total === expected, 'Signed TOS URL length mismatch');
    return { url, transport: 'tos-signed-url', tos_uri: uri };
  }
  async providerRequest(method, suffix, body) {
    const credential = await this.resolveCredentials();
    let response;
    try {
      response = await this.fetch(`${credential.base}/contents/generations/tasks${suffix}`, { method, redirect: 'error',
        headers: { Authorization: `Bearer ${credential.key}`, 'Content-Type': 'application/json' },
        ...(body ? { body: JSON.stringify(body) } : {}), signal: AbortSignal.timeout(120000) });
    } catch { const error = new Error('Provider connection uncertain; do not resubmit this attempt'); error.uncertain = true; throw error; }
    let value;
    try { value = await response.json(); } catch { const error = new Error('Provider returned an unreadable response; submission outcome may be uncertain'); error.uncertain = true; throw error; }
    if (!response.ok) {
      const error = new Error(`Seedance HTTP ${response.status}: ${value.error?.code || 'provider-error'}: ${publicError({ message: value.error?.message || 'Request refused' }, credential.key)}`);
      error.uncertain = response.status >= 500; error.providerCode = value.error?.code; throw error;
    }
    return value;
  }
  async submit(args) {
    return this.exclusive(args, async dir => {
      const file = path.join(dir, 'task.json'); const state = await readJSON(file);
      if (state.taskId) return this.view(state);
      requireValue(state.status === 'prepared', 'Attempt is not prepared; uncertain/failed submissions must not be resubmitted');
      // Materializing references has no model generation side effect.
      const content = []; const transports = [];
      for (const asset of state.assets) {
        const media = await this.mediaURL(asset, dir); const type = asset.role === 'reference_audio' ? 'audio_url' : 'image_url';
        content.push({ type, [type]: { url: media.url }, role: asset.role });
        transports.push({ assetId: asset.assetId, sha256: asset.sha256, transport: media.transport,
          ...(asset.label ? { label: asset.label, description: asset.description } : {}), ...(media.tos_uri ? { tos_uri: media.tos_uri } : {}) });
      }
      content.push({ type: 'text', text: await fs.readFile(path.join(dir, 'prompt.txt'), 'utf8') });
      const request = { model: state.model, content, ...state.settings };
      const bodyBytes = Buffer.byteLength(JSON.stringify(request));
      requireValue(bodyBytes <= BODY_LIMIT, `Video request exceeds ${BODY_LIMIT} bytes; configure a working server TOS signer`);
      await save(path.join(dir, 'submitted-inputs.json'), { assets: transports, settings: state.settings, model: state.model, bodyBytes,
        promptSha256: sha(content.at(-1).text), credentialSource: 'dsh-provider', systemRoleSupported: false });
      state.status = 'submission-unknown'; state.submittedAt = new Date().toISOString(); await save(file, state);
      try {
        const response = await this.providerRequest('POST', '', request);
        requireValue(typeof response.id === 'string' && response.id.length > 0, 'Provider returned no task id; do not resubmit');
        state.taskId = response.id; state.status = 'queued'; state.providerResponse = response; await save(file, state);
      } catch (error) {
        state.status = error.uncertain || !error.providerCode ? 'submission-unknown' : 'failed';
        state.error = publicError(error); await save(file, state); throw new Error(state.error);
      }
      return this.view(state);
    });
  }
  async abandon(args) {
    return this.exclusive(args, async dir => {
      requireValue(args.attemptId.startsWith('step_final-'), 'Only a video preparation can be abandoned');
      const file = path.join(dir, 'task.json'); const state = await readJSON(file);
      if (state.status === 'abandoned' && !state.taskId) return this.view(state);
      requireValue(state.status === 'prepared' && !state.taskId, 'Only an unsubmitted prepared attempt can be abandoned');
      state.status = 'abandoned'; state.abandonedAt = new Date().toISOString();
      await save(file, state); return this.view(state);
    });
  }
  async reconcile(args) {
    return this.exclusive(args, async dir => {
      requireValue(args.confirmed === true, 'Confirm the provider task matches this attempt before binding');
      requireValue(typeof args.taskId === 'string' && /^cgt-[a-zA-Z0-9-]+$/.test(args.taskId), 'Invalid taskId');
      const file = path.join(dir, 'task.json'); const state = await readJSON(file);
      if (state.taskId === args.taskId) return this.view(state);
      requireValue(state.status === 'submission-unknown' && !state.taskId, 'Only an unknown submission without a taskId can be reconciled');
      const response = await this.providerRequest('GET', `/${encodeURIComponent(args.taskId)}`);
      requireValue(response.id === args.taskId && ['queued', 'running', ...TERMINAL].includes(response.status), 'Provider task identity or status mismatch');
      requireValue(!response.model || response.model === state.model, 'Provider task model differs from this attempt');
      for (const [key, expected] of Object.entries(state.settings)) {
        requireValue(response[key] === undefined || response[key] === expected, `Provider task ${key} differs from this attempt`);
      }
      state.taskId = args.taskId; state.status = response.status; state.providerResponse = response;
      state.reconciliation = { taskId: args.taskId, confirmedByCaller: true, boundAt: new Date().toISOString(),
        submittedAt: state.submittedAt, note: 'Caller confirmed the task against request evidence; no generation was resubmitted.' };
      delete state.error; await save(file, state); return this.view(state);
    });
  }
  async status(args) {
    return this.exclusive(args, async dir => {
      const file = path.join(dir, 'task.json');
      if (!(await exists(file))) {
        const error = new Error('Video task is not prepared; task.json is missing');
        error.code = 'ads-video/task-missing';
        throw error;
      }
      const state = await readJSON(file);
      if (!state.taskId || TERMINAL.has(state.status)) return this.view(state);
      const response = await this.providerRequest('GET', `/${encodeURIComponent(state.taskId)}`);
      requireValue(response.id === state.taskId && ['queued', 'running', ...TERMINAL].includes(response.status), 'Provider task identity or status mismatch');
      requireValue(!response.model || response.model === state.model, 'Provider task model differs from this attempt');
      for (const [key, expected] of Object.entries(state.settings)) {
        requireValue(response[key] === undefined || response[key] === expected, `Provider task ${key} differs from this attempt`);
      }
      state.status = response.status; state.providerResponse = response; state.checkedAt = new Date().toISOString();
      if (response.error) state.error = { code: response.error.code, message: publicError(response.error) };
      await save(file, state); return this.view(state);
    });
  }
  async inspect(args) {
    requireValue(typeof args.taskId === 'string' && /^cgt-[a-zA-Z0-9-]+$/.test(args.taskId), 'Invalid taskId');
    // Read-only migration diagnostic: verify DSH provider access without creating a video.
    return this.providerRequest('GET', `/${encodeURIComponent(args.taskId)}`);
  }
  async download(args) {
    return this.exclusive(args, async dir => {
      const file = path.join(dir, 'task.json'); const state = await readJSON(file);
      requireValue(state.status === 'succeeded', 'Video is not successful yet');
      const target = path.join(dir, 'generated', 'video.mp4');
      if (!state.videoFile || !await exists(target)) {
        const url = new URL(state.providerResponse?.content?.video_url);
        requireValue(url.protocol === 'https:' && !url.username && !url.password, 'Missing provider output URL');
        const response = await this.fetch(url, { redirect: 'error', signal: AbortSignal.timeout(180000) });
        requireValue(response.ok && response.body, 'Video download failed');
        await fs.mkdir(path.dirname(target), { recursive: true, mode: 0o700 });
        const part = target + '.part'; const handle = await fs.open(part, 'w', 0o600); const hash = createHash('sha256'); let size = 0;
        try { for await (const chunk of response.body) { size += chunk.length; requireValue(size <= 512 * 1024 * 1024, 'Video too large'); hash.update(chunk); await handle.write(chunk); } }
        finally { await handle.close(); }
        requireValue(size > 0, 'Empty video output'); await fs.rename(part, target);
        state.videoFile = 'generated/video.mp4'; state.videoBytes = size; state.videoSha256 = hash.digest('hex'); await save(file, state);
      }
      return { file: state.videoFile, bytes: state.videoBytes, sha256: state.videoSha256, taskId: state.taskId };
    });
  }
  async readVideo(args) {
    const dir = await this.bind(args); const state = await readJSON(path.join(dir, 'task.json'));
    requireValue(state.status === 'succeeded' && state.videoFile, 'Video not downloaded');
    requireValue(Number.isSafeInteger(args.offset) && args.offset >= 0 && args.offset <= state.videoBytes, 'Invalid video offset');
    const handle = await fs.open(path.join(dir, 'generated/video.mp4'), 'r');
    try {
      const buffer = Buffer.alloc(Math.min(256 * 1024, state.videoBytes - args.offset));
      const { bytesRead } = await handle.read(buffer, 0, buffer.length, args.offset);
      return { offset: args.offset, total: state.videoBytes, data: buffer.subarray(0, bytesRead).toString('base64'), sha256: state.videoSha256 };
    } finally { await handle.close(); }
  }
  async handle(method, args) {
    const routes = { 'video/health': () => this.health(), 'video/upload': () => this.upload(args),
      'video/mask': () => this.maskFaces(args), 'video/read-mask': () => this.readMaskedImage(args), 'video/prepare': () => this.prepare(args),
      'video/submit': () => this.submit(args), 'video/status': () => this.status(args), 'video/download': () => this.download(args),
      'video/read': () => this.readVideo(args), 'video/inspect': () => this.inspect(args),
      'video/abandon': () => this.abandon(args), 'video/reconcile': () => this.reconcile(args) };
    requireValue(routes[method], 'Unknown video method'); return routes[method]();
  }
}
