import { createHash } from 'node:crypto';
import { promises as fs } from 'node:fs';
import path from 'node:path';
import os from 'node:os';

const TERMINAL = new Set(['SUCCEEDED', 'FAILED', 'CANCELLED', 'EXPIRED']);
const RATIOS = ['16:9', '4:3', '1:1', '3:4', '9:16', '21:9'];
const BUILTIN_MODELS = {
  'magi-2': {
    resolutions: ['1080p'],
    fixedResolution: '1080p',
    ratios: RATIOS,
    minDuration: 4,
    maxDuration: 30,
  },
};
const sha = value => createHash('sha256').update(value).digest('hex');
const homePath = value => path.resolve(String(value).replace(/^~(?=\/|$)/, os.homedir()));
const requireValue = (test, message) => { if (!test) throw new Error(message); };
const readJSON = async file => JSON.parse(await fs.readFile(file, 'utf8'));

async function save(file, value) {
  await fs.mkdir(path.dirname(file), { recursive: true, mode: 0o700 });
  const temp = `${file}.${process.pid}.${Math.random().toString(16).slice(2)}.tmp`;
  await fs.writeFile(temp, JSON.stringify(value, null, 2) + '\n', { mode: 0o600 });
  await fs.rename(temp, file);
}

/** Resolve the LibTV model profile and force a model's fixed resolution. */
export function resolveLibtvSettings(model, config, settings) {
  const source = config?.models?.[model] ?? BUILTIN_MODELS[model];
  requireValue(source && typeof source === 'object', `LibTV model ${model} has no settings profile`);
  const input = settings ?? {};
  const duration = input.duration;
  const ratio = input.ratio;
  const resolution = source.fixedResolution ?? input.resolution ?? source.resolutions?.[0];
  requireValue(Number.isInteger(duration) && duration >= (source.minDuration ?? 4) && duration <= (source.maxDuration ?? 30),
    `LibTV model ${model} duration must be ${source.minDuration ?? 4}-${source.maxDuration ?? 30} seconds`);
  requireValue(typeof ratio === 'string' && (source.ratios ?? RATIOS).includes(ratio),
    `LibTV model ${model} does not support ratio ${ratio}`);
  requireValue(typeof resolution === 'string' && (source.resolutions ?? [source.fixedResolution]).includes(resolution),
    `LibTV model ${model} does not support resolution ${resolution}`);
  return { ratio, duration, resolution, count: 1 };
}

export class LibtvTasks {
  constructor(ctx, config = {}, deps = {}) {
    this.ctx = ctx;
    this.config = config;
    const dshHome = homePath(process.env.DSH_HOME || '~/.dsh');
    this.root = homePath(config.runsRoot || path.join(dshHome, 'ads-video/runs'));
    this.projectId = config.projectId;
    this.model = config.model || 'magi-2';
    this.endpoint = config.endpoint || 'https://mcp.liblib.tv/mcp';
    this.fetch = deps.fetch || globalThis.fetch;
    this.clientFactory = deps.clientFactory;
  }

  location(args) {
    requireValue(/^ads-[a-f0-9]{16}$/.test(args?.runId || ''), 'Invalid runId');
    requireValue(/^step_final-[a-z0-9-]{1,80}$/.test(args?.attemptId || ''), 'Invalid attemptId');
    requireValue(typeof args.sessionId === 'string' && args.sessionId.length > 0 && args.sessionId.length < 200, 'Missing sessionId');
    return path.join(this.root, args.runId, 'attempts', args.attemptId, 'libtv');
  }

  async accessToken() {
    requireValue(this.ctx.credentials && typeof this.ctx.credentials.readRecord === 'function', 'DSH credentials are not available');
    let record = await this.ctx.credentials.readRecord('mcp-client/libtv');
    requireValue(record?.kind === 'grant' && record.payload?.type === 'mcp-oauth-grant', 'LibTV OAuth grant is not available; connect LibTV first');
    const expiring = record.payload.expiresAt !== undefined && record.payload.expiresAt <= Date.now() + 30_000;
    if (expiring) {
      const manager = this.ctx.get?.('mcpManager');
      requireValue(manager && typeof manager.probe === 'function', 'LibTV OAuth grant expired; reconnect LibTV');
      await manager.probe('LibTV', { timeoutMs: 30_000 });
      record = await this.ctx.credentials.readRecord('mcp-client/libtv');
      requireValue(record?.kind === 'grant' && record.payload?.type === 'mcp-oauth-grant', 'LibTV OAuth grant is not available after refresh');
    }
    const token = record.payload.tokens?.access_token;
    requireValue(typeof token === 'string' && token.length > 0, 'LibTV access token is missing');
    return token;
  }

  async mcp() {
    if (this.clientFactory) return this.clientFactory();
    const { Client, StreamableHTTPClientTransport } = await import('@modelcontextprotocol/client');
    const client = new Client({ name: 'dsh-ads-video', version: '0.1.0' }, { capabilities: {} });
    const transport = new StreamableHTTPClientTransport(this.endpoint, {
      requestInit: { headers: { Authorization: `Bearer ${await this.accessToken()}` } },
    });
    await client.connect(transport);
    return client;
  }

  async callTool(name, args) {
    const client = await this.mcp();
    try {
      const result = await client.callTool({ name, arguments: args });
      if (result.isError) throw new Error(`LibTV ${name} failed`);
      const structured = result.structuredContent;
      if (structured && typeof structured === 'object') return structured;
      const text = result.content?.find(item => item.type === 'text')?.text;
      requireValue(typeof text === 'string' && text.trim(), `LibTV ${name} returned no readable result`);
      return JSON.parse(text);
    } finally {
      await client.close?.().catch?.(() => {});
    }
  }

  async health() {
    let granted = false;
    try { await this.accessToken(); granted = true; } catch { /* reported below */ }
    return {
      version: '0.1.0', serverManaged: true, provider: 'libtv', projectId: this.projectId,
      model: this.model, endpoint: this.endpoint, credentialConfigured: granted,
      resolution: resolveLibtvSettings(this.model, this.config, { ratio: '16:9', duration: 5, resolution: '720p' }).resolution,
    };
  }

  async prepare(args) {
    const dir = this.location(args);
    requireValue(typeof args.prompt === 'string' && args.prompt.trim() && Buffer.byteLength(args.prompt) < 1024 * 1024, 'Missing or oversized LibTV prompt');
    requireValue(this.projectId, 'LibTV projectId is not configured');
    const imageNodes = Array.isArray(args.imageNodes) ? args.imageNodes : [];
    const audioNodes = Array.isArray(args.audioNodes) ? args.audioNodes : [];
    for (const node of [...imageNodes, ...audioNodes]) {
      requireValue(typeof node === 'string' && /^[A-Za-z]-[A-Za-z0-9]+$/.test(node), 'Invalid LibTV reference node ID');
    }
    const intent = args.intent || (imageNodes.length || audioNodes.length ? 'reference' : 'generate');
    requireValue(['generate', 'reference', 'edit', 'extend'].includes(intent), 'Invalid LibTV intent');
    const settings = resolveLibtvSettings(this.model, this.config, args.settings);
    const requestHash = sha(JSON.stringify({ prompt: args.prompt, settings, model: this.model, projectId: this.projectId, imageNodes, audioNodes, intent }));
    const file = path.join(dir, 'task.json');
    try {
      const old = await readJSON(file);
      requireValue(old.requestHash === requestHash, 'LibTV attempt already prepared with different inputs');
      return this.view(old);
    } catch (error) {
      if (error?.code !== 'ENOENT') throw error;
    }
    const state = {
      runId: args.runId, sessionId: args.sessionId, attemptId: args.attemptId,
      projectId: this.projectId, model: this.model, settings, prompt: args.prompt,
      imageNodes, audioNodes, intent, requestHash, status: 'prepared', provider: 'libtv',
      serverManaged: true, createdAt: new Date().toISOString(),
    };
    await save(file, state);
    return this.view(state);
  }

  async findNodeId(state, file) {
    const project = await this.callTool('read_project', { projectId: this.projectId, view: 'nodes' });
    const name = `LibTV ${state.runId} ${state.attemptId}`;
    const node = project?.nodes?.find(item => item?.data?.name === name);
    if (node?.id) {
      state.nodeId = node.id;
      await save(file, state);
      return node.id;
    }
    return undefined;
  }

  async submit(args) {
    const dir = this.location(args);
    const file = path.join(dir, 'task.json');
    const state = await readJSON(file);
    if (state.taskId) return this.view(state);
    requireValue(state.status === 'prepared', 'LibTV attempt is not prepared; do not resubmit an unknown submission');
    const name = `LibTV ${state.runId} ${state.attemptId}`;
    let result;
    try {
      const arguments_ = {
        projectId: this.projectId,
        name,
        model: state.model,
        prompt: state.prompt,
        params: state.settings,
        run: true,
        idempotencyKey: `libtv-${state.runId}-${state.attemptId}`,
        intent: state.intent || (state.imageNodes?.length || state.audioNodes?.length ? 'reference' : 'generate'),
      };
      if (state.imageNodes?.length) arguments_.referenceImageNodes = state.imageNodes;
      if (state.audioNodes?.length) arguments_.referenceAudioNodes = state.audioNodes;
      result = await this.callTool('generate_video', arguments_);
      state.providerResponse = result;
    } catch (error) {
      // The tool waits for completion. A timeout or transport drop still leaves
      // a new node behind; recover that node by its unique name and never resubmit.
      state.error = String(error?.message || error).slice(0, 1500);
    }
    try {
      const nodeId = result?.operationResult?.subjectNodeId
        ?? result?.plan?.nodeId
        ?? result?.node?.id
        ?? result?.nodeId
        ?? await this.findNodeId(state, file);
      requireValue(typeof nodeId === 'string' && nodeId, 'LibTV generate_video created no recoverable node');
      state.nodeId = nodeId;
      const node = await this.callTool('read_node', { projectId: this.projectId, node: nodeId });
      const taskId = node?.node?.data?.taskInfo?.taskId;
      state.taskId = typeof taskId === 'string' && taskId ? taskId : undefined;
      state.status = state.taskId ? 'queued' : 'submission-unknown';
      state.submittedAt = new Date().toISOString();
      await save(file, state);
      return this.view(state);
    } catch (error) {
      state.status = 'submission-unknown';
      state.error = String(error?.message || error).slice(0, 1500);
      await save(file, state);
      throw new Error(state.error);
    }
  }

  async nodeResult(state, file) {
    const node = await this.callTool('read_node', { projectId: this.projectId, node: state.nodeId });
    const info = node?.node?.data?.taskInfo;
    const url = node?.node?.data?.url?.[0];
    if (info?.status === 2 && typeof url === 'string' && /^https:\/\//.test(url)) {
      state.status = 'succeeded';
      state.nodeKey = state.nodeId;
      state.videoUrl = url;
      state.durationSec = node?.node?.resourceMeta?.items?.[0]?.durationSec;
      state.error = undefined;
      await save(file, state);
      return this.view(state);
    }
    if (info && info.loading === false) {
      state.status = 'failed';
      state.error = info.failedReason || 'LibTV node generation did not succeed';
      await save(file, state);
      return this.view(state);
    }
    state.status = 'running';
    await save(file, state);
    return this.view(state);
  }

  async status(args) {
    const dir = this.location(args);
    const file = path.join(dir, 'task.json');
    const state = await readJSON(file);
    if (state.status === 'succeeded' || state.status === 'failed' || state.status === 'cancelled' || state.status === 'expired') return this.view(state);
    if (!state.taskId && state.nodeId) {
      const node = await this.callTool('read_node', { projectId: this.projectId, node: state.nodeId });
      const taskId = node?.node?.data?.taskInfo?.taskId;
      if (typeof taskId === 'string' && taskId) {
        state.taskId = taskId;
        state.status = 'queued';
        await save(file, state);
      } else if (node?.node?.data?.taskInfo?.loading === true) {
        state.status = 'running';
        await save(file, state);
        return this.view(state);
      } else if (node?.node?.data?.url?.[0]) {
        return this.nodeResult(state, file);
      } else {
        state.status = 'submission-unknown';
        await save(file, state);
        return this.view(state);
      }
    }
    requireValue(typeof state.taskId === 'string' && state.taskId, 'LibTV attempt has no task_id');
    let result;
    try {
      result = await this.callTool('task_status', { project_id: this.projectId, task_id: state.taskId });
    } catch (error) {
      if (state.nodeId) {
        const fallback = await this.nodeResult(state, file);
        if (fallback.status === 'succeeded' || fallback.status === 'failed') return fallback;
        state.error = String(error?.message || error).slice(0, 1500);
        await save(file, state);
        return fallback;
      }
      throw error;
    }
    state.providerResponse = result;
    const outcome = String(result.outcome || '').toUpperCase();
    if (!outcome || !TERMINAL.has(outcome)) {
      state.status = 'running';
      await save(file, state);
      return this.view(state);
    }
    if (outcome !== 'SUCCEEDED') {
      state.status = outcome === 'CANCELLED' ? 'cancelled' : outcome === 'EXPIRED' ? 'expired' : 'failed';
      state.error = result.error ? JSON.stringify(result.error).slice(0, 1500) : 'LibTV task did not succeed';
      await save(file, state);
      return this.view(state);
    }
    const artifact = result.artifacts?.find(item => item.kind === 'video');
    if (!artifact?.node_key && state.nodeId) return this.nodeResult(state, file);
    requireValue(artifact?.node_key, 'LibTV succeeded without a video node');
    const node = await this.callTool('read_node', { projectId: this.projectId, node: artifact.node_key });
    const url = node?.node?.data?.url?.[0];
    requireValue(typeof url === 'string' && /^https:\/\//.test(url), 'LibTV node has no readable video URL');
    state.status = 'succeeded';
    state.nodeKey = artifact.node_key;
    state.resourceId = artifact.resource_id;
    state.videoUrl = url;
    state.durationSec = node.node.resourceMeta?.items?.[0]?.durationSec;
    await save(file, state);
    return this.view(state);
  }

  async collect(args) {
    const dir = this.location(args);
    let state = await readJSON(path.join(dir, 'task.json'));
    if (state.status !== 'succeeded') state = await this.status(args);
    requireValue(state.status === 'succeeded' && state.videoUrl, 'LibTV task is not ready to collect');
    const target = path.join(dir, 'video.mp4');
    const response = await this.fetch(state.videoUrl, { redirect: 'error', signal: AbortSignal.timeout(180_000) });
    requireValue(response.ok, `LibTV video download failed: HTTP ${response.status}`);
    const bytes = Buffer.from(await response.arrayBuffer());
    requireValue(bytes.length > 0, 'LibTV video download is empty');
    await fs.writeFile(target, bytes);
    const updated = { ...state, videoFile: 'video.mp4', bytes: bytes.length, sha256: sha(bytes), checkedAt: new Date().toISOString() };
    await save(path.join(dir, 'task.json'), updated);
    return this.view(updated);
  }

  view(state) {
    return { ...state, serverManaged: true, ...(state.status === 'succeeded' ? { videoAvailable: Boolean(state.videoUrl) } : {}) };
  }

  async handle(method, args) {
    const routes = {
      'libtv/health': () => this.health(),
      'libtv/prepare': () => this.prepare(args),
      'libtv/submit': () => this.submit(args),
      'libtv/status': () => this.status(args),
      'libtv/collect': () => this.collect(args),
    };
    requireValue(routes[method], 'Unknown LibTV method');
    return routes[method]();
  }
}
