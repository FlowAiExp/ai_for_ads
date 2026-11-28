"""Offline checks for reference purpose, snapshots and actual 04 request assembly."""
import base64
import contextlib
import copy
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
from input_stage import materialize_images, validate_face_result
from matching import matching_sources, checked_matching_files, validate_matching_knowledge, used_matching_ids
from production import locked_production, video_settings
from video_stage import prepare_video, matching_for_video, render_user_prompt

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


class MatchingTests(unittest.TestCase):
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
            case = root / 'cases/demo'; (case / 'matching').mkdir(parents=True)
            (case / 'product.png').write_bytes(IMAGE); (case / 'matching/ref.png').write_bytes(IMAGE)
            production = {'视频时长': 15, '画幅': '9:16', '清晰度': '720p', '是否生成音频': False,
                          '主播是否穿戴': '否', '主播是否口播': '否', '语音语言': '英文', '画风': '真人感', '全片听感': '现场听感'}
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
            with patch.object(pipeline, 'ROOT', root), patch.object(pipeline, 'DshWeb', Client), contextlib.redirect_stdout(io.StringIO()):
                pipeline.main(['init', '--case', str(case / 'case.json')])
            run = next((root / 'runs').iterdir()); state = pipeline.read_json(run / 'state.json')
            self.assertEqual(state['matching_images'][0]['说明'], '只用指定物件')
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
            (run / 'attempts/00-test').mkdir(parents=True)
            class Client:
                def rpc(self, method, args, **kwargs):
                    calls.append((method, args))
                    if method == 'video/upload': return {'complete': True, 'received': args['total']}
                    if method == 'video/mask': return {'bytes': len(processed), 'sha256': digest}
                    if method == 'video/read-mask': return {'data': base64.b64encode(processed).decode(), 'offset': 0, 'sha256': digest}
                    raise AssertionError(method)
            materialize_images(Client(), run, state, run / 'attempts/00-test',
                               {'images': [{'index': 1, 'faces': []}], 'matching_images': [{'id': 'matching-01', 'faces': [[1, 1, 100, 100]]}]}, pipeline.save_json)
            self.assertEqual(state['effective_images'], ['inputs/p.png'])
            chosen = state['effective_matching_images'][0]
            self.assertEqual(chosen['id'], 'matching-01'); self.assertEqual(chosen['说明'], '指定物件')
            self.assertEqual((run / chosen['file']).read_bytes(), processed)
            checked_matching_files(run, state)
            self.assertTrue(all(args['assetId'] == 'matching-01' for _, args in calls))
            with self.assertRaises(DshError):
                materialize_images(Client(), run, state, run / 'attempts/00-other', {'images': [{'index': 1, 'faces': []}]}, pipeline.save_json)

    def test_matching_sources_and_knowledge_reach_every_text_stage(self):
        b = brief(); b['搭配要求'] = [{'内容': '开场已有搭配', '来源': '搭配要求'}]; b['搭配图片文字'] = []
        original = {'搭配要求': '开场已有搭配', '制作参数': {'视频时长': 15, '画幅': '9:16', '清晰度': '720p',
                    '是否生成音频': False, '主播是否穿戴': '否', '主播是否口播': '否', '语音语言': '英文', '画风': '真人感', '全片听感': '现场听感'}}
        refs = [{'素材编号': 'matching-01', '说明': '指定对象'}]
        knowledge = [{'素材编号': 'matching-01', '对象': '搭配物', '可见描述': '浅色表面', '用途': '组合展示', '局限': ''}]
        results = {'00': {'客户信息整理': b}, '01': {'搭配参考': knowledge}, '02': {'本片展示搭配': [arrangement()]}}
        pipeline.validate_customer_provenance(b, original, 1, ['matching-01'])
        for stage in ('00', '01', '02', '03'):
            value = pipeline.stage_input(stage, original, results, refs)
            self.assertEqual(value['搭配参考图'], refs)
            if stage in ('00', '01'): self.assertEqual(value['搭配要求'], original['搭配要求'])
            if stage in ('02', '03'): self.assertEqual(value['商品理解']['搭配参考'], knowledge)
        validate_matching_knowledge(knowledge, ['matching-01'])
        with self.assertRaises(DshError): validate_matching_knowledge(knowledge, ['matching-02'])
        self.assertEqual(used_matching_ids(results['02']), ['matching-01'])
        b['搭配要求'][0]['来源'] = '搭配图:matching-02'
        with self.assertRaises(DshError): pipeline.validate_customer_provenance(b, original, 1, ['matching-01'])

    def make_video_fixture(self, root):
        (root / 'config').mkdir(); shutil.copyfile(PROJECT / 'config/video_stage.json', root / 'config/video_stage.json')
        for name in ('ecommerce-hosts', 'ecommerce-locations'):
            pipeline.save_json(root / '.agents/skills' / name / 'assets.json', {'assets': {'P001-room-image': {'sha256': DIGEST, 'bytes': len(IMAGE)}}} if name.endswith('locations') else {'assets': {}})
        run = root / 'runs/ads-aaaaaaaaaaaaaaaa'; (run / 'inputs').mkdir(parents=True)
        (run / 'inputs/p.png').write_bytes(IMAGE); (run / 'inputs/m.png').write_bytes(IMAGE)
        production = {'视频时长': 15, '画幅': '9:16', '清晰度': '720p', '是否生成音频': False, '主播是否穿戴': '否',
                      '主播是否口播': '否', '语音语言': '英文', '画风': '真人感', '全片听感': '现场听感'}
        writer = {'本片创作基础': {'主播': {'是否启用': '否', '编号': ''}, '基础穿搭': {'是否启用': '否'}, '场地': {'编号': 'P001'}},
                  '口播字幕与配时': {'口播全文': ''}, '本片展示搭配': [arrangement()]}
        pipeline.save_json(run / 'input.json', {'制作参数': production})
        pipeline.save_json(run / '02/result.json', writer); pipeline.save_json(run / '02/effective.json', production)
        pipeline.save_json(run / '03/result.json', {'详细分镜剧本': '组合已在开场成立', '创作资产补充建议': [
            {'补充编号': 'B01', '类别': '搭配物', '名称': '搭配参考', '内容要求': '展示已定的组合关系',
             '沿用依据与限制': '保持指定对象外观', '生图提示词': '制作一张静态参考图',
             '可用参考资产': [{'资源位置': 'private-generation-reference.png'}]}]})
        (run / '03/director.md').write_text('组合已在开场成立')
        ref = {'id': 'matching-01', 'file': 'inputs/m.png', '说明': '只取指定对象', 'sha256': DIGEST}
        state = {'run_id': run.name, 'session_id': run.name, 'video_settings': video_settings(production), 'locked_production': locked_production(production),
                 'images': ['inputs/p.png'], 'effective_images': ['inputs/p.png'], 'matching_images': [ref], 'effective_matching_images': [dict(ref)],
                 'steps': {'02': {'status': 'completed', 'attempt': '02', 'result': '02/result.json', 'effective_production': '02/effective.json'},
                           '03': {'status': 'completed', 'attempt': '03', 'result': '03/result.json'}}}
        return run, state, writer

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
                    if method == 'video/prepare': return {**config, 'settings': args['settings'], 'assets': [
                        {'assetId': 'P001-room-image', 'sha256': DIGEST, 'bytes': len(IMAGE), 'source': 'dsh-installed-skill'},
                        *uploaded.values()]}
                    raise AssertionError(method)
            with contextlib.redirect_stdout(io.StringIO()):
                prepare_video(Client(), root, run, state, [1], PROJECT / 'prompts/v2/04_视频生成用户提示词.md', pipeline.save_json, supplemental)
            attempt = run / state['steps']['04']['attempt']
            request = pipeline.read_json(attempt / 'prepare-request.json')
            self.assertEqual(request['matching'][0]['assetId'], 'matching-01')
            self.assertIn('开场已经组合好', request['matching'][0]['说明'])
            self.assertIn('图片3（matching-01）', request['userPrompt'])
            self.assertEqual(request['matching'][1]['assetId'], 'generated-01')
            self.assertIn('对应补充建议 B01', request['userPrompt'])
            self.assertIn('展示已定的组合关系', request['userPrompt'])
            self.assertIn('保持指定对象外观', request['userPrompt'])
            self.assertNotIn('制作一张静态参考图', request['userPrompt'])
            self.assertNotIn('private-generation-reference.png', request['userPrompt'])
            self.assertIn('图片4（generated-01）', request['userPrompt'])
            snapshots = pipeline.read_json(attempt / 'matching-selection.json')['supplemental']
            self.assertEqual((run / snapshots[0]['file']).read_bytes(), IMAGE)
            mapping = pipeline.read_json(attempt / 'media-map.json')['references']
            self.assertEqual([(x['label'], x['number']) for x in mapping], [('room', 1), ('product', 2), ('matching', 3), ('matching', 4)])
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
            with self.assertRaises(DshError): matching_for_video(run, state, writer, file)

    def test_image_budget_fails_before_upload(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder); run, state, writer = self.make_video_fixture(root)
            state['images'] *= 7; state['effective_images'] *= 7
            state['matching_images'].append({**state['matching_images'][0], 'id': 'matching-02'})
            state['effective_matching_images'].append(dict(state['matching_images'][1]))
            writer['本片展示搭配'][0]['参考素材'].append('matching-02')
            pipeline.save_json(run / '02/result.json', writer)
            methods = []
            class Client:
                def rpc(self, method, args, **kwargs):
                    methods.append(method)
                    if method == 'video/health': return {'tosBucket': pipeline.read_json(root / 'config/video_stage.json')['tosBucket'], 'matchingReferences': True}
                    raise AssertionError(method)
            with self.assertRaises(DshError):
                prepare_video(Client(), root, run, state, list(range(1, 8)), PROJECT / 'prompts/v2/04_视频生成用户提示词.md', pipeline.save_json)
            self.assertEqual(methods, ['video/health'])


if __name__ == '__main__': unittest.main()
