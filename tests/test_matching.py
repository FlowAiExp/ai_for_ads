"""Offline checks for reference purpose, snapshots and actual 04 request assembly."""
import base64
from functools import partial
import contextlib
import copy
import os
import hashlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import run_pipeline as pipeline
from dsh_web import DshError
from input_stage import checked_product_files, materialize_images, validate_face_result
from matching import matching_sources, checked_matching_files, validate_matching_knowledge, used_matching_ids
from production import locked_production, video_settings

# These fixtures represent existing runs created under the ten-field rules.
locked_production = partial(locked_production, rules="legacy-ten")
from test_pipeline import director_fixture, product_fixture, writer_fixture
from video_stage import _director, collect_video, prepare_video, matching_for_video, reconcile_video, render_user_prompt, selected_creative_assets, submit_video

PROJECT = Path(__file__).resolve().parents[1]
IMAGE = b'\x89PNG\r\n\x1a\nreference-bytes'
DIGEST = hashlib.sha256(IMAGE).hexdigest()


def arrangement(refs=None):
    return {'对象': '搭配物', '选择来源': '客户指定', '外观': '浅色织物表面',
            '使用关系': '与目标商品组合展示', '初始状态': '开场已经组合好',
            '变化安排': '', '参考素材': refs if refs is not None else ['matching-01'],
            '保持要求': ['保留参考外观']}


def brief():
    return {k: [] for k in pipeline.CUSTOMER_SECTIONS}


class PreparedVideoClient:
    def __init__(self, config):
        self.config = config
        self.calls = []
        self.uploads = {}
        self.tasks = {}
        self.fail_prepare_once = False
        self.drop_prepare_once = False
        self.race_submit = False

    def rpc(self, method, args, **kwargs):
        self.calls.append((method, copy.deepcopy(args)))
        if method == 'video/health':
            return {**self.config, 'matchingReferences': True, 'preparationReselection': True, 'manualReconciliation': True}
        attempt = args['attemptId']
        if method == 'video/upload':
            self.uploads.setdefault(attempt, {})[args['assetId']] = {'assetId': args['assetId'], 'sha256': args['sha256'],
                'bytes': args['total'], 'source': 'client-upload'}
            return {'complete': True, 'received': args['total']}
        if method == 'video/prepare':
            if self.drop_prepare_once:
                self.drop_prepare_once = False
                raise DshError('Connection timed out before prepare reached the server')
            assets = [{'assetId': row['assetId'], 'sha256': 'a' * 64, 'bytes': 1, 'source': 'dsh-installed-skill'}
                      for row in args['creativeAssets'] if row.get('label') == 'host']
            assets += [self.uploads[attempt][asset_id] for asset_id in args['products']]
            assets += [{'assetId': 'P001-room-image', 'sha256': DIGEST, 'bytes': len(IMAGE), 'source': 'dsh-installed-skill'}]
            assets += [self.uploads[attempt][row['assetId']] for row in args.get('matching', [])]
            reply = {**self.config, 'status': 'prepared', **{key: args[key] for key in ('runId', 'sessionId', 'attemptId')},
                     'settings': args['settings'], 'assets': assets}
            self.tasks[attempt] = reply
            if self.fail_prepare_once:
                self.fail_prepare_once = False
                raise DshError('Connection timed out after prepare succeeded')
            return copy.deepcopy(reply)
        if method == 'video/status':
            if attempt not in self.tasks:
                raise DshError('ENOENT: missing task.json', code='ads-video/task-missing')
            return copy.deepcopy(self.tasks[attempt])
        if method == 'video/abandon':
            task = self.tasks[attempt]
            if self.race_submit:
                task.update(status='queued', taskId='cgt-existing')
            if task['status'] != 'prepared' or task.get('taskId'):
                raise DshError('Only an unsubmitted prepared attempt can be abandoned')
            task['status'] = 'abandoned'
            return copy.deepcopy(task)
        raise AssertionError(method)


class MatchingTests(unittest.TestCase):
    def test_c003_and_outdoor_p002_resolve_without_changing_defaults(self):
        skills = PROJECT / '.agents/skills'
        hosts = pipeline.read_json(skills / 'ecommerce-hosts/assets.json')
        locations = pipeline.read_json(skills / 'ecommerce-locations/assets.json')
        self.assertEqual(hosts['defaults'], {'host': 'Z001', 'outfit': 'C002', 'image_asset': 'Z001-C002-original-image'})
        for skill, manifest, asset_id in (
                ('ecommerce-hosts', hosts, 'Z001-C003-original-image'),
                ('ecommerce-locations', locations, 'P002-room-image')):
            with self.subTest(asset_id=asset_id):
                row = manifest['assets'][asset_id]
                self.assertRegex(row['sha256'], r'^[0-9a-f]{64}$')
                self.assertLess(row['bytes'], 30 * 1024 * 1024)
                # Media bytes are not committed; a clone resolves them through the
                # content-addressed TOS object recorded in the manifest.
                self.assertEqual(row['tos_key'], f'ai-for-ads/assets/{row["sha256"]}/{row["tos_key"].rsplit("/", 1)[-1]}')
                self.assertRegex(row['tos_key'].rsplit('/', 1)[-1], r'\.(png|jpg|jpeg|wav)$')
                file = (skills / skill / row['file']).resolve()
                self.assertIn((skills / skill).resolve(), file.parents)
                self.assertIn(file.suffix.lower(), {'.png', '.jpg', '.jpeg'})
                if file.is_file():
                    data = file.read_bytes()
                    self.assertTrue(data.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff')))
                    self.assertEqual(len(data), row['bytes'])
                    self.assertEqual(hashlib.sha256(data).hexdigest(), row['sha256'])
        writer = writer_fixture(spoken=False)
        self.assertEqual([x['assetId'] for x in selected_creative_assets(hosts, locations, {"主播是否口播": "否"}, {"主播": "Z001", "穿搭": "C002", "场地": "P001", "出镜": "是"})],
                         ['Z001-C002-original-image', 'P001-room-image'])
        base = writer['本片创作基础']
        base['基础穿搭']['编号'] = 'C003'
        base['场地']['编号'] = 'P002'
        assets = selected_creative_assets(hosts, locations, {"主播是否口播": "否"}, {"主播": "Z001", "穿搭": "C003", "场地": "P002", "出镜": "是"})
        self.assertEqual([x['assetId'] for x in assets], ['Z001-C003-original-image', 'P002-room-image'])
        template = (PROJECT / 'prompts/common/step_final_视频生成.md').read_text(encoding='utf-8')
        prompt, refs = render_user_prompt(template, assets, ['product-01'],
                                         host_kind=hosts['assets']['Z001-C003-original-image']['kind'])
        self.assertEqual([(x['assetId'], x['number']) for x in refs],
                         [('Z001-C003-original-image', 1), ('product-01', 2), ('P002-room-image', 3)])
        self.assertNotIn('遮脸标记', prompt)
        base['基础穿搭']['归属主播编号'] = 'Z002'
        with self.assertRaises(DshError):
            selected_creative_assets(hosts, locations, {"主播是否口播": "否"}, {"主播": "", "穿搭": "C003", "场地": "P002", "出镜": "是"})
        base['基础穿搭']['是否启用'] = '否'
        base['主播']['是否启用'] = '否'
        self.assertEqual([x['assetId'] for x in selected_creative_assets(hosts, locations, {"主播是否口播": "否"}, {"主播": "", "穿搭": "", "场地": "P002", "出镜": "是"})],
                         ['P002-room-image'])

    def test_template_checks_do_not_treat_reference_text_as_placeholders(self):
        assets = [{'assetId': 'P001-room-image', 'label': 'room', 'role': 'reference_image'}]
        matching = [{'id': 'generated-01', '说明': '{"参考": "已定组合"}'}]
        prompt, refs = render_user_prompt('{主播参考说明}\n{参考素材清单}', assets, ['product-01'], matching)
        self.assertIn(matching[0]['说明'], prompt)
        self.assertEqual(refs[-1]['number'], 3)
        with self.assertRaises(DshError):
            render_user_prompt('{主播参考说明}\n{参考素材清单}\n{未定义字段}', assets, ['product-01'], matching)

    def test_invalid_face_rows_fail_before_processing(self):
        for images in ([{'index': 1, 'faces': []}, 'extra'], [{'index': True, 'faces': []}],
                       [{'index': 1, 'faces': [], 'extra': 'field'}]):
            with self.subTest(images=images), self.assertRaises(DshError):
                validate_face_result({'images': images}, 1)

    def test_case_matching_paths_ids_and_text_types(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); case = root / 'case'; case.mkdir()
            (case / 'ref.png').write_bytes(IMAGE); (root / 'outside.png').write_bytes(IMAGE)
            row = {'id': 'matching-01', 'file': 'ref.png', '说明': ''}
            self.assertEqual(matching_sources({'matching_images': [row]}, case)[0]['file'], (case / 'ref.png').resolve())
            minimal = {'id': row['id'], 'file': row['file']}
            self.assertEqual(matching_sources({'matching_images': [minimal]}, case)[0]['说明'], '')
            for rows in ([row, row], [{**row, 'file': '../outside.png'}],
                         [{**row, 'id': '../x'}], [{**row, '说明': None}], None):
                with self.subTest(rows=rows), self.assertRaises(DshError):
                    matching_sources({'matching_images': rows}, case)
        with self.assertRaises(DshError):
            pipeline.customer_sources({'搭配要求': None})

    def test_init_snapshots_matching_and_retains_legacy_case_support(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); (root / 'config').mkdir()
            shutil.copyfile(PROJECT / 'config/stage_models.json', root / 'config/stage_models.json')
            shutil.copyfile(PROJECT / 'config/video_stage.json', root / 'config/video_stage.json')
            (root / 'config/yy').mkdir()
            shutil.copyfile(PROJECT / 'config/yy/models.json', root / 'config/yy/models.json')
            case = root / 'cases/demo'; (case / 'matching').mkdir(parents=True)
            (case / 'product.png').write_bytes(IMAGE); (case / 'matching/ref.png').write_bytes(IMAGE)
            production = {'视频时长': 15, '画幅': '9:16', '清晰度': '720p', '语音语言': '英文'}
            pipeline.save_json(case / 'input.json', {'制作参数': production, '搭配要求': '开场已有搭配'})
            pipeline.save_json(case / 'case.json', {'input': 'input.json', 'images': ['product.png'], 'matching_images': [
                {'id': 'matching-01', 'file': 'matching/ref.png', '说明': '只用指定物件'}]})
            calls = []
            class Client:
                base = 'http://127.0.0.1:63646/'
                def __init__(self, *args): pass
                def rpc(self, method, args, **kwargs):
                    calls.append(method)
                    if method == 'session/modelCatalog':
                        schedule = pipeline.load_stage_models(root / 'config/stage_models.json')
                        return {'groups': [{'id': 'volcengine-ark', 'models': [{'id': x['model']} for x in schedule.values()]}]}
                    if method == 'video/health': return {'matchingReferences': True}
                    if method == 'health': return {}
                    if method == 'model': return {'selected': {k: v for k, v in args.items() if k != 'sessionId'}}
                    raise AssertionError(method)
                def request(self, method, args):
                    calls.append(method)
                    if method == 'session/create': return {'sessionId': args['sessionId']}
                    if method == 'skills/list': return {'skills': [{'name': x} for x in pipeline.SKILLS]}
                    raise AssertionError(method)
            with patch.object(pipeline, 'ROOT', root), patch.object(pipeline, 'DshWeb', Client), \
                    patch.dict(os.environ, {'TEXT_BACKEND': 'dsh'}), contextlib.redirect_stdout(io.StringIO()):
                pipeline.main(['init', '--case', str(case / 'case.json')])
            run = next((root / 'runs').iterdir()); state = pipeline.read_json(run / 'state.json')
            self.assertEqual(state['matching_images'][0]['说明'], '只用指定物件')
            self.assertEqual(state['locked_production'], production)
            self.assertEqual(state['production_rules'], 'anchor-four-v1')
            self.assertIs(state['video_settings']['generate_audio'], True)
            self.assertEqual((run / state['matching_images'][0]['file']).read_bytes(), IMAGE)
            (case / 'matching/ref.png').write_bytes(b'changed')
            checked_matching_files(run, state)
            self.assertNotIn('session/prompt', calls)
            (run / state['matching_images'][0]['file']).write_bytes(b'tampered')
            with self.assertRaises(DshError): checked_matching_files(run, state)

    def test_stage00_processes_both_pools_without_losing_reference_identity(self):
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder); (run / 'inputs').mkdir(); (run / 'inputs/p.png').write_bytes(IMAGE)
            (run / 'inputs/m.png').write_bytes(IMAGE)
            state = {'run_id': 'ads-' + 'a' * 16, 'session_id': 'session', 'images': ['inputs/p.png'],
                     'matching_images': [{'id': 'matching-01', 'file': 'inputs/m.png', '说明': '指定物件', 'sha256': DIGEST}]}
            processed = b'processed-image'; digest = hashlib.sha256(processed).hexdigest(); calls = []
            (run / 'attempts/step0-test').mkdir(parents=True)
            class Client:
                def rpc(self, method, args, **kwargs):
                    calls.append((method, args))
                    if method == 'video/upload': return {'complete': True, 'received': args['total']}
                    if method == 'video/mask': return {'bytes': len(processed), 'sha256': digest}
                    if method == 'video/read-mask': return {'data': base64.b64encode(processed).decode(), 'offset': 0, 'sha256': digest}
                    raise AssertionError(method)
            materialize_images(Client(), run, state, run / 'attempts/step0-test',
                               {'images': [{'index': 1, 'faces': []}], 'matching_images': [{'id': 'matching-01', 'faces': [[1, 1, 100, 100]]}]}, '', pipeline.save_json, mask_faces=True)
            self.assertEqual(state['effective_images'], ['inputs/p.png'])
            chosen = state['effective_matching_images'][0]
            self.assertEqual(chosen['id'], 'matching-01'); self.assertEqual(chosen['说明'], '指定物件')
            self.assertEqual((run / chosen['file']).read_bytes(), processed)
            checked_matching_files(run, state)
            self.assertTrue(all(args['assetId'] == 'matching-01' for _, args in calls))
            materialize_images(Client(), run, state, run / 'attempts/step0-other', {'images': [{'index': 1, 'faces': []}]}, '', pipeline.save_json)
            self.assertEqual(state['effective_matching_images'][0]['file'], 'inputs/m.png')

    def test_matching_metadata_cannot_drift_from_stage00_even_with_valid_content(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); run, state, _ = self.make_video_fixture(root)
            checked_matching_files(run, state)
            for changed in ({'说明': 'different purpose'}, {'original': 'inputs/other.png'},
                            {'original_sha256': '0' * 64}, {'effective': 'inputs/other.png'}):
                tampered = copy.deepcopy(state)
                tampered['effective_matching_images'][0].update(changed)
                with self.subTest(changed=changed), self.assertRaises(DshError):
                    checked_matching_files(run, tampered)
            same_bytes = run / 'inputs/other.png'; same_bytes.write_bytes(IMAGE)
            tampered = copy.deepcopy(state)
            tampered['effective_matching_images'][0]['file'] = 'inputs/other.png'
            with self.assertRaisesRegex(DshError, 'manifest'):
                checked_matching_files(run, tampered)
            tampered = copy.deepcopy(state); tampered['effective_matching_images'] = []
            with self.assertRaisesRegex(DshError, 'manifest'):
                checked_matching_files(run, tampered)
            for pool in (None, ['invalid'], [state['matching_images'][0]] * 2):
                with self.subTest(pool=pool), self.assertRaises(DshError):
                    checked_matching_files(run, {**state, 'matching_images': pool})

    def test_stage00_rechecks_matching_original_before_recording_output(self):
        with tempfile.TemporaryDirectory() as folder:
            run = Path(folder); (run / 'inputs').mkdir()
            (run / 'inputs/p.png').write_bytes(IMAGE); (run / 'inputs/m.png').write_bytes(IMAGE)
            attempt = run / 'attempts/step0-test'; attempt.mkdir(parents=True)
            state = {'run_id': 'ads-' + 'a' * 16, 'session_id': 'session', 'images': ['inputs/p.png'],
                     'matching_images': [{'id': 'matching-01', 'file': 'inputs/m.png', '说明': '', 'sha256': DIGEST}]}
            class Client:
                def rpc(self, method, args, **kwargs):
                    if method == 'video/upload':
                        (run / 'inputs/m.png').write_bytes(b'changed during processing')
                        return {'complete': True, 'received': args['total']}
                    if method == 'video/mask': return {'bytes': len(IMAGE), 'sha256': DIGEST}
                    if method == 'video/read-mask': return {'data': base64.b64encode(IMAGE).decode(), 'offset': 0, 'sha256': DIGEST}
                    raise AssertionError(method)
            with self.assertRaisesRegex(DshError, 'Matching image differs'):
                materialize_images(Client(), run, state, attempt,
                                   {'images': [{'index': 1, 'faces': [[1, 1, 100, 100]]}],
                                    'matching_images': [{'id': 'matching-01', 'faces': []}]}, '', pipeline.save_json, mask_faces=True)
            self.assertFalse((attempt / 'image-manifest.json').exists())

    def test_matching_sources_and_knowledge_reach_every_text_stage(self):
        b = brief(); b['搭配要求'] = [{'内容': '开场已有搭配', '来源': '搭配要求'}]; b['搭配图片文字'] = []
        original = {'搭配要求': '开场已有搭配', '制作参数': {'视频时长': 15, '画幅': '9:16', '清晰度': '720p',
                    '是否生成音频': '否', '主播是否穿戴': '否', '主播是否口播': '否', '语音语言': '英文', '画风': '真人感', '全片听感': '现场听感'}}
        refs = [{'素材编号': 'matching-01', '说明': '指定对象'}]
        knowledge = [{'素材编号': 'matching-01', '对象': '搭配物', '可见描述': '浅色表面', '用途': '组合展示', '局限': ''}]
        results = {'step0': {'客户信息整理': b}, 'step1': {'搭配参考': knowledge}, 'step2': {'本片展示搭配': [arrangement()]}}
        pipeline.validate_customer_provenance(b, original, 1, ['matching-01'])
        for stage in ('step0', 'step1', 'step2', 'step4'):
            value = pipeline.stage_input(stage, original, results, refs, rules="legacy-ten")
            self.assertEqual(value['搭配参考图'], refs)
            if stage in ('step0', 'step1'): self.assertEqual(value['搭配要求'], original['搭配要求'])
            if stage in ('step2', 'step4'): self.assertEqual(value['商品理解']['搭配参考'], knowledge)
        validate_matching_knowledge(knowledge, ['matching-01'])
        with self.assertRaises(DshError): validate_matching_knowledge(knowledge, ['matching-02'])
        self.assertEqual(used_matching_ids(results['step2']), ['matching-01'])
        b['搭配要求'][0]['来源'] = '搭配图:matching-02'
        with self.assertRaises(DshError): pipeline.validate_customer_provenance(b, original, 1, ['matching-01'])

    def make_video_fixture(self, root):
        (root / 'config').mkdir()
        pipeline.save_json(root / 'config/video_stage.json', {'provider': 'volcengine-ark',
            'model': 'seedance-test', 'video_profile': 'seedance-fast-ark', 'tosBucket': 'test-bucket'})
        for name in ('ecommerce-hosts', 'ecommerce-locations'):
            pipeline.save_json(root / '.agents/skills' / name / 'assets.json', {'assets': {'P001-room-image': {'sha256': DIGEST, 'bytes': len(IMAGE)}}} if name.endswith('locations') else {'assets': {}})
        run = root / 'runs/ads-aaaaaaaaaaaaaaaa'; (run / 'inputs').mkdir(parents=True)
        (run / 'inputs/p.png').write_bytes(IMAGE); (run / 'inputs/m.png').write_bytes(IMAGE)
        production = {'视频时长': 15, '画幅': '9:16', '清晰度': '720p', '是否生成音频': '否', '主播是否穿戴': '否',
                      '主播是否口播': '否', '语音语言': '英文', '画风': '真人感', '全片听感': '现场听感'}
        writer = writer_fixture(production=production)
        writer['本片创作基础']['主播'].update({'是否启用': '否', '编号': '', '名称': '', '选择来源': '',
                                             '匹配依据': '', '身份与表演资料': '', '声音资料与局限': ''})
        writer['本片创作基础']['基础穿搭'].update({'是否启用': '否', '编号': '', '名称': '', '归属主播编号': '',
                                               '选择来源': '', '匹配依据': '', '完整套装描述': ''})
        writer['本片展示搭配'] = [arrangement()]
        suggestion = {'排序序号': 1, '补充编号': 'B01', '类别': '搭配物', '名称': '搭配参考',
                      '必要性与现有缺口': '已有资料缺少关键搭配对象的参考', '内容要求': '展示已定的组合关系',
                      '沿用依据与限制': '保持指定对象外观', '关联事件编号': ['E01']}
        writer['创作资产补充建议'] = [suggestion]
        director = director_fixture(writer=writer, production=production)
        director['创作资产补充建议'][0].update({'生图提示词': '制作一张静态参考图',
            '可用参考资产': [{'资产标识': 'candidate-image', '来源': '测试资料', '资源位置': 'private-generation-reference.png',
                            '媒体类型': '图片', '参考用途': '搭配物外观', '保持内容': '同一对象',
                            '使用限制': '仅作参考', '核验状态': '未绑定'}]})
        pipeline.save_json(run / 'input.json', {'制作参数': production, '补充素材生图提示词': '是'})
        pipeline.save_json(run / 'step2/result.json', writer); pipeline.save_json(run / 'step2/effective.json', pipeline.effective_production(production, {}, rules="legacy-ten"))
        pipeline.save_json(run / 'step4/result.json', director)
        (run / 'step4/director.md').write_text(director['详细分镜剧本'])
        ref = {'id': 'matching-01', 'file': 'inputs/m.png', '说明': '只取指定对象', 'sha256': DIGEST}
        state = {'run_id': run.name, 'session_id': run.name, 'selection': {'主播': '', '穿搭': '', '场地': 'P001', '出镜': '自动'},
                 'video_settings': video_settings(production), 'locked_production': locked_production(production),
                 'images': ['inputs/p.png'], 'effective_images': ['inputs/p.png'], 'matching_images': [ref], 'effective_matching_images': [dict(ref)],
                 'steps': {'step2': {'status': 'completed', 'attempt': 'step2', 'result': 'step2/result.json', 'effective_production': 'step2/effective.json'},
                           'step4': {'status': 'completed', 'attempt': 'step4', 'result': 'step4/result.json'}}}
        image_record = {'index': 1, 'original': 'inputs/p.png', 'effective': 'inputs/p.png',
                        'original_sha256': DIGEST, 'sha256': DIGEST, 'faces': [], 'changed': False}
        state['product_images'] = [{'index': 1, 'file': 'inputs/p.png', 'sha256': DIGEST}]
        state['effective_product_images'] = [image_record]
        state['steps']['step0'] = {'status': 'completed', 'attempt': 'step0'}
        pipeline.save_json(run / 'step0/image-manifest.json', {'images': [image_record], 'matching_images': [dict(ref)]})
        return run, state, writer

    def test_matching_description_names_object_and_keeps_adopted_requirements_without_mutation(self):
        with tempfile.TemporaryDirectory() as folder:
            run, state, writer = self.make_video_fixture(Path(folder))
            item = arrangement()
            item.update({'对象': '裸粉色尖头后带细跟鞋', '使用关系': '与目标连衣裙相配',
                         '初始状态': '开场已穿好', '变化安排': '结尾仍穿着',
                         '保持要求': ['从开场即穿着', '保留后带连接，不替换为无后带鞋']})
            writer['本片展示搭配'] = [item]
            before = copy.deepcopy((state, writer))
            matching, adopted = matching_for_video(run, state, writer)
            self.assertEqual(adopted, ['matching-01'])
            self.assertEqual(matching[0]['说明'],
                             '只取指定对象 参考对象：裸粉色尖头后带细跟鞋。'
                             '本片用法：与目标连衣裙相配；开场已穿好；结尾仍穿着。'
                             '保持要求：从开场即穿着；保留后带连接，不替换为无后带鞋。')
            self.assertNotIn(item['外观'], matching[0]['说明'])
            self.assertEqual((state, writer), before)
            self.assertEqual(matching[0]['file'], state['effective_matching_images'][0]['file'])
            self.assertEqual(matching[0]['sha256'], DIGEST)

    def test_shared_matching_image_keeps_each_object_requirements_and_adoption_order(self):
        with tempfile.TemporaryDirectory() as folder:
            run, state, writer = self.make_video_fixture(Path(folder))
            other = {**state['matching_images'][0], 'id': 'matching-02'}
            state['matching_images'].append(other)
            state['effective_matching_images'].append(dict(other))
            manifest = pipeline.read_json(run / 'step0/image-manifest.json')
            manifest['matching_images'] = copy.deepcopy(state['effective_matching_images'])
            pipeline.save_json(run / 'step0/image-manifest.json', manifest)
            chair = {**arrangement(), '对象': '阿迪朗克椅', '保持要求': ['保留原木色']}
            table = {**arrangement(), '对象': '边桌', '保持要求': ['桌面不放无关物品']}
            writer['本片展示搭配'] = [arrangement(['matching-02']), chair, copy.deepcopy(chair), table]
            matching, adopted = matching_for_video(run, state, writer)
            self.assertEqual(adopted, ['matching-02', 'matching-01'])
            self.assertEqual([row['id'] for row in matching], adopted)
            note = matching[1]['说明']
            self.assertEqual(note.count('参考对象：阿迪朗克椅。'), 1)
            self.assertIn('保持要求：保留原木色。 参考对象：边桌。', note)
            self.assertIn('保持要求：桌面不放无关物品。', note)
            creative = [{'assetId': 'P001-room-image', 'label': 'room', 'role': 'reference_image'}]
            template = (PROJECT / 'prompts/common/step_final_视频生成.md').read_text()
            prompt, references = render_user_prompt(template, creative, ['product-01'], matching)
            self.assertEqual([(row['assetId'], row['number']) for row in references],
                             [('product-01', 1), ('P001-room-image', 2), ('matching-02', 3), ('matching-01', 4)])
            self.assertIn('@图片4 ：参考对象：阿迪朗克椅', prompt)
            self.assertNotIn('matching-01', prompt)

    def test_empty_matching_requirements_do_not_invent_a_constraint(self):
        with tempfile.TemporaryDirectory() as folder:
            run, state, writer = self.make_video_fixture(Path(folder))
            writer['本片展示搭配'] = [{**arrangement(), '保持要求': []}]
            matching, _ = matching_for_video(run, state, writer)
            self.assertEqual(matching[0]['说明'],
                             '只取指定对象 参考对象：搭配物。本片用法：与目标商品组合展示；开场已经组合好。')
            self.assertNotIn('保持要求', matching[0]['说明'])

    def test_matching_description_only_deduplicates_equal_text_and_never_truncates_requirements(self):
        with tempfile.TemporaryDirectory() as folder:
            run, state, writer = self.make_video_fixture(Path(folder))
            long_requirement = '保留每处已定连接与固定关系；' * 80 + '末尾保持要求也必须保留'
            item = arrangement()
            item.update({'变化安排': item['初始状态'],
                         '保持要求': ['保留原木色', '保留原木色', '保留浅原木色', long_requirement]})
            writer['本片展示搭配'] = [item]
            matching, _ = matching_for_video(run, state, writer)
            note = matching[0]['说明']
            self.assertEqual(note.count(item['初始状态']), 1)
            self.assertEqual(note.count('保留原木色'), 1)
            self.assertIn('保留浅原木色', note)
            self.assertIn(long_requirement, note)
            self.assertTrue(note.endswith('末尾保持要求也必须保留。'))

    def test_unadopted_matching_images_and_text_only_arrangements_add_no_image_entry(self):
        with tempfile.TemporaryDirectory() as folder:
            run, state, writer = self.make_video_fixture(Path(folder))
            template = (PROJECT / 'prompts/common/step_final_视频生成.md').read_text()
            creative = [{'assetId': 'P001-room-image', 'label': 'room', 'role': 'reference_image'}]
            for rows in ([], [arrangement([])]):
                with self.subTest(rows=rows):
                    writer['本片展示搭配'] = rows
                    matching, adopted = matching_for_video(run, state, writer)
                    self.assertEqual((matching, adopted), ([], []))
                    prompt, references = render_user_prompt(template, creative, ['product-01'], matching)
                    self.assertEqual([row['assetId'] for row in references], ['product-01', 'P001-room-image'])
                    self.assertNotIn('参考对象：', prompt)
                    self.assertNotIn('没有参考图', prompt)

    def test_prepare_uploads_matching_and_supplement_preserving_purpose_without_an_actor(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); run, state, writer = self.make_video_fixture(root)
            requests = []; uploaded = {}
            (root / 'generated.png').write_bytes(IMAGE)
            supplemental = root / 'supplemental.json'
            pipeline.save_json(supplemental, [{'id': 'generated-01', 'file': 'generated.png',
                                              '说明': '按已定方案制作', '补充编号': 'B01'}])
            config = pipeline.read_json(root / 'config/video_stage.json')
            class Client:
                def rpc(self, method, args, **kwargs):
                    requests.append((method, copy.deepcopy(args)))
                    if method == 'video/health': return {**config, 'matchingReferences': True}
                    if method == 'video/upload':
                        uploaded[args['assetId']] = {'assetId': args['assetId'], 'sha256': args['sha256'], 'bytes': args['total'], 'source': 'client-upload'}
                        return {'complete': True, 'received': args['total']}
                    if method == 'video/prepare': return {**config, 'status': 'prepared',
                        **{key: args[key] for key in ('runId', 'sessionId', 'attemptId')}, 'settings': args['settings'], 'assets': [
                        uploaded['product-01'],
                        {'assetId': 'P001-room-image', 'sha256': DIGEST, 'bytes': len(IMAGE), 'source': 'dsh-installed-skill'},
                        *[row for key, row in uploaded.items() if key != 'product-01']]}
                    raise AssertionError(method)
            with contextlib.redirect_stdout(io.StringIO()):
                prepare_video(Client(), root, run, state, [1], PROJECT / 'prompts/common/step_final_视频生成.md', pipeline.save_json, supplemental)
            attempt = run / state['steps']['step_final']['attempt']
            request = pipeline.read_json(attempt / 'prepare-request.json')
            self.assertIs(request['settings']['generate_audio'], False)
            self.assertEqual(request['matching'][0]['assetId'], 'matching-01')
            self.assertIn('开场已经组合好', request['matching'][0]['说明'])
            self.assertIn('@图片3 ：参考对象：搭配物', request['userPrompt'])
            self.assertNotIn(request['matching'][0]['说明'], request['userPrompt'])
            self.assertNotIn('matching-01', request['userPrompt'])
            self.assertNotIn('浅色织物表面', request['userPrompt'])
            self.assertEqual(request['matching'][1]['assetId'], 'generated-01')
            self.assertIn('对应补充建议 B01', request['userPrompt'])
            self.assertIn('展示已定的组合关系', request['userPrompt'])
            self.assertIn('保持指定对象外观', request['userPrompt'])
            self.assertNotIn('制作一张静态参考图', request['userPrompt'])
            self.assertNotIn('private-generation-reference.png', request['userPrompt'])
            self.assertIn('@图片4 ：', request['userPrompt'])
            snapshots = pipeline.read_json(attempt / 'matching-selection.json')['supplemental']
            self.assertEqual((run / snapshots[0]['file']).read_bytes(), IMAGE)
            mapping = pipeline.read_json(attempt / 'media-map.json')['references']
            self.assertEqual([(x['label'], x['number']) for x in mapping], [('product', 1), ('room', 2), ('matching', 3), ('matching', 4)])
            self.assertFalse(any(method == 'video/submit' for method, _ in requests))

    def test_supplemental_image_links_existing_suggestion_and_does_not_replace_input(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); run, state, writer = self.make_video_fixture(root)
            (root / 'generated.png').write_bytes(IMAGE)
            row = {'id': 'generated-01', 'file': 'generated.png', '说明': '按已定方案制作', '补充编号': 'B01'}
            file = root / 'supplemental.json'; pipeline.save_json(file, [row])
            matching, adopted = matching_for_video(run, state, writer, file)
            self.assertEqual(adopted, ['matching-01']); self.assertEqual(matching[-1]['id'], 'generated-01')
            self.assertEqual(state['matching_images'][0]['id'], 'matching-01')
            pipeline.save_json(file, [{k: v for k, v in row.items() if k != '说明'}])
            matching, _ = matching_for_video(run, state, writer, file)
            self.assertIn('对应补充建议 B01', matching[-1]['说明'])
            pipeline.save_json(file, [{**row, '说明': None}])
            with self.assertRaises(DshError): matching_for_video(run, state, writer, file)
            pipeline.save_json(file, [{**row, '补充编号': 'B02'}])
            matching, _ = matching_for_video(run, state, writer, file)
            self.assertNotIn('generated-01', [item['id'] for item in matching])
            self.assertTrue(any('B02' in issue for issue in state['content_issues']))

    def test_image_budget_fails_before_upload(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); run, state, writer = self.make_video_fixture(root)
            state['images'] *= 7; state['effective_images'] *= 7
            state['matching_images'].append({**state['matching_images'][0], 'id': 'matching-02'})
            state['effective_matching_images'].append(dict(state['matching_images'][1]))
            writer['本片展示搭配'][0]['参考素材'].append('matching-02')
            pipeline.save_json(run / 'step2/result.json', writer)
            methods = []
            class Client:
                def rpc(self, method, args, **kwargs):
                    methods.append(method)
                    if method == 'video/health': return {'tosBucket': pipeline.read_json(root / 'config/video_stage.json')['tosBucket'], 'matchingReferences': True}
                    raise AssertionError(method)
            with self.assertRaises(DshError):
                prepare_video(Client(), root, run, state, list(range(1, 8)), PROJECT / 'prompts/common/step_final_视频生成.md', pipeline.save_json)
            self.assertEqual(methods, ['video/health'])

    def test_product_versions_reject_original_effective_and_manifest_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            run, state, _ = self.make_video_fixture(Path(folder))
            self.assertEqual(checked_product_files(run, state, True)[0]['sha256'], DIGEST)
            (run / 'inputs/p.png').write_bytes(b'different-product')
            with self.assertRaisesRegex(DshError, 'snapshot'):
                checked_product_files(run, state, True)
            (run / 'inputs/p.png').write_bytes(IMAGE)
            manifest = pipeline.read_json(run / 'step0/image-manifest.json')
            manifest['images'][0]['sha256'] = '0' * 64
            pipeline.save_json(run / 'step0/image-manifest.json', manifest)
            with self.assertRaisesRegex(DshError, 'manifest'):
                checked_product_files(run, state, True)
            state['product_images'][0]['file'] = str(run / 'inputs/p.png')
            with self.assertRaises(DshError):
                checked_product_files(run, state)

    def test_changed_product_is_rejected_before_any_upload(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); run, state, _ = self.make_video_fixture(root)
            (run / 'inputs/p.png').write_bytes(IMAGE + b'changed')
            client = PreparedVideoClient(pipeline.read_json(root / 'config/video_stage.json'))
            with self.assertRaisesRegex(DshError, 'snapshot'):
                prepare_video(client, root, run, state, [1], PROJECT / 'prompts/common/step_final_视频生成.md', pipeline.save_json)
            self.assertFalse(any(method in {'video/upload', 'video/prepare', 'video/abandon'} for method, _ in client.calls))

    def test_reselect_only_abandons_prepared_and_preserves_history(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            root = Path(folder); run, state, _ = self.make_video_fixture(root)
            client = PreparedVideoClient(pipeline.read_json(root / 'config/video_stage.json'))
            args = (client, root, run, state, [1], PROJECT / 'prompts/common/step_final_视频生成.md', pipeline.save_json)
            prepare_video(*args)
            old = state['steps']['step_final']['attempt']
            with self.assertRaisesRegex(DshError, 'reselect'):
                prepare_video(*args)
            prepare_video(*args, reselect=True)
            self.assertNotEqual(state['steps']['step_final']['attempt'], old)
            self.assertEqual(state['video_history'][0]['attempt'], old)
            self.assertEqual(state['video_history'][0]['status'], 'abandoned')
            self.assertEqual(client.tasks[Path(old).name]['status'], 'abandoned')
            self.assertTrue((run / old / 'prepared.json').is_file())
            self.assertFalse(any(method == 'video/submit' for method, _ in client.calls))
            state['steps']['step_final']['status'] = 'submission-unknown'
            with self.assertRaisesRegex(DshError, 'unknown'):
                prepare_video(*args, reselect=True)

    def test_submit_racing_reselection_is_not_abandoned_or_duplicated(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            root = Path(folder); run, state, _ = self.make_video_fixture(root)
            client = PreparedVideoClient(pipeline.read_json(root / 'config/video_stage.json'))
            args = (client, root, run, state, [1], PROJECT / 'prompts/common/step_final_视频生成.md', pipeline.save_json)
            prepare_video(*args)
            old = state['steps']['step_final']['attempt']
            client.race_submit = True
            with self.assertRaisesRegex(DshError, 'unsubmitted'):
                prepare_video(*args, reselect=True)
            self.assertEqual(state['steps']['step_final']['attempt'], old)
            self.assertNotIn('video_history', state)
            self.assertEqual(sum(method == 'video/prepare' for method, _ in client.calls), 1)
            collect_video(client, run, state, pipeline.save_json)
            self.assertEqual(state['steps']['step_final']['status'], 'queued')
            self.assertEqual(state['steps']['step_final']['task_id'], 'cgt-existing')

    def test_collect_recovers_free_preparation_without_submitting_generation(self):
        for drop_before in (False, True):
            with self.subTest(drop_before=drop_before), tempfile.TemporaryDirectory() as folder:
                root = Path(folder); run, state, _ = self.make_video_fixture(root)
                client = PreparedVideoClient(pipeline.read_json(root / 'config/video_stage.json'))
                client.drop_prepare_once = drop_before
                client.fail_prepare_once = not drop_before
                with self.assertRaises(DshError):
                    prepare_video(client, root, run, state, [1], PROJECT / 'prompts/common/step_final_视频生成.md', pipeline.save_json)
                attempt = state['steps']['step_final']['attempt']
                self.assertEqual(state['steps']['step_final']['status'], 'preparation-unknown')
                self.assertTrue((run / attempt / 'expected-assets.json').is_file())
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    collect_video(client, run, state, pipeline.save_json)
                self.assertEqual(state['steps']['step_final']['status'], 'prepared')
                self.assertEqual(state['steps']['step_final']['attempt'], attempt)
                self.assertIn('尚未提交', output.getvalue())
                self.assertEqual(sum(method == 'video/prepare' for method, _ in client.calls), 2 if drop_before else 1)
                self.assertFalse(any(method == 'video/submit' for method, _ in client.calls))

    def test_failed_upload_still_has_a_navigable_attempt(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); run, state, _ = self.make_video_fixture(root)
            client = PreparedVideoClient(pipeline.read_json(root / 'config/video_stage.json'))
            original = client.rpc
            def fail_upload(method, args, **kwargs):
                if method == 'video/upload':
                    raise DshError('Upload failed')
                return original(method, args, **kwargs)
            with patch.object(client, 'rpc', side_effect=fail_upload), self.assertRaises(DshError):
                prepare_video(client, root, run, state, [1], PROJECT / 'prompts/common/step_final_视频生成.md', pipeline.save_json)
            self.assertEqual(state['steps']['step_final']['status'], 'failed')
            self.assertTrue((run / state['steps']['step_final']['attempt'] / 'prompt.txt').is_file())
            self.assertIn(state['steps']['step_final']['attempt'], (run / 'README.md').read_text())

    def test_supplemental_paths_and_duplicate_B_bindings_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); run, state, writer = self.make_video_fixture(root)
            directory = root / 'supplemental'; directory.mkdir()
            (root / 'outside.png').write_bytes(IMAGE)
            (directory / 'inside.png').write_bytes(IMAGE)
            (directory / 'link.png').symlink_to(root / 'outside.png')
            file = directory / 'assets.json'
            row = {'id': 'generated-01', 'file': 'inside.png', '补充编号': 'B01'}
            for name in (str(root / 'outside.png'), '../outside.png', 'link.png'):
                pipeline.save_json(file, [{**row, 'file': name}])
                with self.subTest(name=name), self.assertRaises(DshError):
                    matching_for_video(run, state, writer, file)
            pipeline.save_json(file, [row, {**row, 'id': 'generated-02'}])
            with self.assertRaisesRegex(DshError, 'one supplemental'):
                matching_for_video(run, state, writer, file)
            director = pipeline.read_json(run / state['steps']['step4']['result'])
            director['创作资产补充建议'][0]['类别'] = '场地'
            pipeline.save_json(run / state['steps']['step4']['result'], director)
            pipeline.save_json(file, [row])
            matching, _ = matching_for_video(run, state, writer, file)
            self.assertNotIn('generated-01', [item['id'] for item in matching])
            self.assertIn('标为场地', (run / 'reports/content-issues.log').read_text())

    def test_director_snapshot_drift_is_accepted_before_upload(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); run, state, _ = self.make_video_fixture(root)
            (run / 'step4/director.md').write_text('Changed after validation')
            client = PreparedVideoClient(pipeline.read_json(root / 'config/video_stage.json'))
            prepare_video(client, root, run, state, [1], PROJECT / 'prompts/common/step_final_视频生成.md', pipeline.save_json)
            self.assertTrue(any(method == 'video/prepare' for method, _ in client.calls))

    def test_unknown_submission_is_never_replayed_and_manual_binding_is_explicit(self):
        with tempfile.TemporaryDirectory() as folder, contextlib.redirect_stdout(io.StringIO()):
            root = Path(folder); run, state, _ = self.make_video_fixture(root)
            client = PreparedVideoClient(pipeline.read_json(root / 'config/video_stage.json'))
            prepare_video(client, root, run, state, [1], PROJECT / 'prompts/common/step_final_视频生成.md', pipeline.save_json)
            task = client.tasks[Path(state['steps']['step_final']['attempt']).name]
            task['status'] = 'submission-unknown'
            state['steps']['step_final']['status'] = 'submission-unknown'
            count = len(client.calls)
            with self.assertRaisesRegex(DshError, 'collect'):
                submit_video(client, run, state, pipeline.save_json)
            self.assertEqual(len(client.calls), count)
            collect_video(client, run, state, pipeline.save_json)
            self.assertEqual(state['steps']['step_final']['status'], 'submission-unknown')
            with self.assertRaisesRegex(DshError, 'confirm'):
                reconcile_video(client, run, state, 'cgt-existing', False, pipeline.save_json)
            def bind(method, args, **kwargs):
                self.assertEqual(method, 'video/reconcile')
                self.assertTrue(args['confirmed'])
                return {'taskId': args['taskId'], 'status': 'running'}
            with patch.object(client, 'rpc', side_effect=bind):
                reconcile_video(client, run, state, 'cgt-existing', True, pipeline.save_json)
            self.assertEqual(state['steps']['step_final']['task_id'], 'cgt-existing')
            self.assertEqual(state['steps']['step_final']['status'], 'running')
            self.assertTrue((run / state['steps']['step_final']['attempt'] / 'reconcile-result.json').is_file())


    def test_director_allows_unreviewed_03_when_review_is_off(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            attempt = root / 'attempts/step4'
            attempt.mkdir(parents=True)
            (attempt / 'director.md').write_text('# director', encoding='utf-8')
            state = {'workflow_mode': 'review-once', 'review_stages': ['step2'],
                     'steps': {'step4': {'status': 'completed', 'attempt': 'attempts/step4'}}}
            self.assertEqual(_director(root, state), '# director')


if __name__ == '__main__': unittest.main()
