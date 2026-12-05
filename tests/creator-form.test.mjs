import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

// Exercise pure form rules without emulating a browser or a backend.
const html = fs.readFileSync(new URL('../video-creator.html', import.meta.url), 'utf8');
const source = html.split('// Shared form rules:')[1].split('// End shared form rules.')[0];
const rules = vm.runInNewContext(`// Shared form rules:${source}\n({castId,creationImageError,creationInput,completedCounts})`);
const plain = value => JSON.parse(JSON.stringify(value));

test('switching to Easy rechecks the combined image budget and library sizes', () => {
  const photos = Array.from({length: 8}, () => ({size: 100}));
  assert.equal(rules.creationImageError(photos, [{size: 100}], 'host'), '');
  assert.match(rules.creationImageError(photos, [{size: 100}], 'simple'), /最多 8 张/);
  assert.match(rules.creationImageError([{file: {size: 20 * 1024 * 1024}}], [], 'simple'), /19MB/);
});

test('Anchor snapshot maps default and legacy labels to stable identities and keeps feedback', () => {
  const input = rules.creationInput({mode:'host', name:'坐垫', details:'商品资料', matching:'原木椅',
    duration:'15 秒', resolution:'720p', ratio:'9:16', voiceLanguage:'英文',
    host:'鹿鹿', scene:'auto', feel:'交给 AI 推荐', brief:'简单演示安装', redoFeedback:'结尾多留两秒'});
  assert.equal(input['客户指定主播'], 'Z001');
  assert.equal(input['场地名字'], 'P002');
  assert.equal(input['重做反馈'], '结尾多留两秒');
  assert.equal(input['创作要求'], '简单演示安装');
  assert.deepEqual(plain(input['制作参数']), {'视频时长':15,'清晰度':'720p','画幅':'9:16','语音语言':'英文','是否生成音频':'是','主播是否出镜':'是'});
});

test('Easy snapshot preserves the original prompt and has only three production fields', () => {
  const input = rules.creationInput({mode:'simple', name:'商品', details:'资料', duration:'10 秒',
    resolution:'720p', ratio:'1:1', brief:'镜头1：原文。', voiceLanguage:'英文', redoFeedback:'修改'});
  assert.equal(input['视频提示词'], '镜头1：原文。');
  assert.equal(Object.keys(input['制作参数']).length, 3);
  assert.equal('客户指定主播' in input, false);
  assert.equal('重做反馈' in input, false);
});

test('weekly and monthly counts include completed videos once and exclude demos', () => {
  const now = new Date('2026-12-05T12:00:00');
  const video = {id:'one', type:'video', generatedAt:'2026-12-04T12:00:00'};
  assert.deepEqual(plain(rules.completedCounts([video, {...video},
    {id:'demo',type:'video',demo:true,generatedAt:'2026-12-04T12:00:00'},
    {id:'older',type:'video',generatedAt:'2026-11-01T12:00:00'}], now)), {week:1,month:1});
});
