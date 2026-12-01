import test from 'node:test';
import assert from 'node:assert/strict';
import { apply, SECTION, stageText } from '../dsh-plugin/index.mjs';

test('stage section is literal, scoped, replaceable, and owner-only', async () => {
  let handler;
  const agents = new Map();
  function makeAgent() {
    const sections = [];
    return {
      sections,
      ctx: {
        systemPrompt: { section(value) { const row = { ...value, active: true }; sections.push(row); return () => { row.active = false; }; } },
        llm: { resolveCallConfig: async () => ({}) }
      },
      model: { select(value) { this.selected = value; } },
      runMaintenance: async fn => fn()
    };
  }
  agents.set('A', makeAgent()); agents.set('B', makeAgent());
  apply({
    effect: () => {},
    connection: { rpc: { handle(path, fn) { assert.equal(path, '/ads-video'); handler = fn; } } },
    sessionController: { resolveAgent: async id => ({ agent: agents.get(id) }) }
  });
  const owner = { principal: { kind: 'owner' } };
  const call = (sessionId, stage, prompt) => handler('stage', { args: { sessionId, stage, prompt } }, null, owner);
  assert.equal((await call('A', 'step1', '{{literal}}')).ok, true);
  assert.equal((await call('B', 'step4', 'B-director')).ok, true);
  assert.equal((await call('A', 'step2', 'A-writer')).ok, true);
  const a = agents.get('A').sections.filter(row => row.active);
  const b = agents.get('B').sections.filter(row => row.active);
  assert.equal(a.length, 1); assert.equal(b.length, 1);
  assert.equal(a[0].name, SECTION); assert.equal(a[0].interpolate, false);
  assert.match(a[0].text, /A-writer/); assert.match(b[0].text, /B-director/);
  assert.equal((await handler('health', {}, null, { principal: { kind: 'guest' } })).ok, false);
  await handler('model', { args: { sessionId: 'A', provider: 'volcengine-ark', model: 'chosen' } }, null, owner);
  assert.equal(agents.get('A').model.selected.model, 'chosen');
  assert.equal(agents.get('B').model.selected, undefined);
});

test('rejects unsupported stages and empty PE', () => {
  assert.throws(() => stageText('step_final', 'prompt'));
  assert.throws(() => stageText('step1', ''));
});
