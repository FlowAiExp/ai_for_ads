import { createHash } from 'node:crypto';
import { VideoTasks } from './video-tasks.mjs';
import { LibtvTasks } from './libtv-tasks.mjs';

export const name = 'ads-video-stage';
export const inject = ['connection', 'sessionController', 'credentials', 'configEditor'];
export const SECTION = 'ads-video:current-stage';

export function stageText(stage, prompt) {
  if (!['step0', 'step1', 'step2', 'step4'].includes(stage) || typeof prompt !== 'string' ||
      !prompt.trim() || Buffer.byteLength(prompt) > 512 * 1024) {
    throw new Error('stage must be step0/step1/step2/step4 and prompt must be nonempty UTF-8 text under 512 KiB');
  }
  return `当前电商视频任务只执行阶段 ${stage}。以下 PE 是当前阶段指令，替换本会话先前阶段的 PE；先前成果作为历史资料保留，不继续执行先前阶段，也不自动执行下一阶段。\n\n${prompt}`;
}

export function apply(ctx, config = {}) {
  const video = new VideoTasks(ctx, config);
  const libtv = new LibtvTasks(ctx, { ...config, ...(config.libtv || {}) });
  const registrations = new Map();
  ctx.effect(() => () => {
    for (const item of registrations.values()) item.dispose();
    registrations.clear();
  });
  // Connection authenticates this channel exactly as it authenticates /api.
  // Restrict this initial deployment to owner peers; do not bypass RemoteAccess
  // for non-owner callers. A multi-user gateway needs explicit session policy.
  ctx.connection.rpc.handle('/ads-video', async (method, payload, _signal, peer) => {
    const fail = (code, message) => ({ ok: false, error: { code, message, details: {} } });
    if (peer.principal?.kind !== 'owner') return fail('remote-access/denied', 'An authenticated owner is required');
    if (method === 'health') return { ok: true, value: { version: '0.4.4', sessionScoped: true, videoTasks: true, faceProcessing: true, matchingReferences: true, preparationReselection: true, manualReconciliation: true } };
    if (method.startsWith('video/')) {
      try { return { ok: true, value: await video.handle(method, payload?.args) }; }
      catch (error) { return fail(error.code || 'ads-video/video-failed', String(error.message || 'Video task failed')); }
    }
    if (method.startsWith('libtv/')) {
      try { return { ok: true, value: await libtv.handle(method, payload?.args) }; }
      catch (error) { return fail(error.code || 'ads-video/libtv-failed', String(error.message || 'LibTV task failed')); }
    }
    if (!['stage', 'model'].includes(method)) return fail('ads-video/not-found', 'Unknown ads-video method');
    try {
      const args = payload?.args;
      if (method === 'model') {
        if (!args || !['sessionId', 'provider', 'model'].every(key => typeof args[key] === 'string' && args[key].trim()) ||
            Object.keys(args).some(key => !['sessionId', 'provider', 'model', 'reasoningEffort'].includes(key))) {
          return fail('ads-video/input-invalid', 'Expected sessionId, provider, model and optional reasoningEffort');
        }
        const found = await ctx.sessionController.resolveAgent(args.sessionId);
        if ('error' in found) throw found.error;
        const { sessionId: _sessionId, ...selected } = args;
        await found.agent.ctx.llm.resolveCallConfig(selected);
        await found.agent.runMaintenance(() => {
          found.agent.model.select(selected);
          return Promise.resolve();
        });
        return { ok: true, value: { selected } };
      }
      if (!args || Object.keys(args).sort().join(',') !== 'prompt,sessionId,stage' ||
          typeof args.sessionId !== 'string' || !args.sessionId.trim()) {
        return fail('ads-video/input-invalid', 'Expected sessionId, stage, prompt');
      }
      const text = stageText(args.stage, args.prompt);
      const found = await ctx.sessionController.resolveAgent(args.sessionId);
      if ('error' in found) throw found.error;
      const agent = found.agent;
      const hash = createHash('sha256').update(args.prompt).digest('hex');
      await agent.runMaintenance(() => {
        const previous = registrations.get(args.sessionId);
        // Register before disposing the old section: no intermediate retirement.
        const dispose = agent.ctx.systemPrompt.section({
          name: SECTION,
          order: 10300,
          text,
          interpolate: false,
          replacement: '电商视频当前阶段已切换；此前阶段 PE 从此处起不再生效，历史输入和成果仍作为资料保留。',
          retirement: '电商视频阶段 PE 已撤销。'
        });
        registrations.set(args.sessionId, { agent, dispose });
        previous?.dispose();
        return Promise.resolve();
      });
      return { ok: true, value: { sessionId: args.sessionId, stage: args.stage, promptSha256: hash } };
    } catch (error) {
      return fail('ads-video/stage-failed', error instanceof Error ? error.message : 'Stage registration failed');
    }
  });
}
