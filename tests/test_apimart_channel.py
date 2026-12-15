import base64
from datetime import datetime, timedelta, UTC
import io
import json
import os
import re
import tempfile
import time
import unittest
from pathlib import Path

import httpx
from PIL import Image
from starlette.testclient import TestClient

from apimart_channel import __version__
from apimart_channel.dashboard import DashboardAssets, build as build_dashboard
from apimart_channel.server import APIMart, create_app, create_execution
from apimart_channel.store import Store


def _png_bytes(color=(12, 34, 56)) -> bytes:
    buf = io.BytesIO()
    Image.new('RGB', (16, 16), color=color).save(buf, format='PNG')
    return buf.getvalue()


class APIMartChannelTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self._tmp.name) / 'state.sqlite3')
        self.key = base64.urlsafe_b64encode(os.urandom(32)).decode('ascii')
        self.mgmt_token = 'm' * 40
        self.exec_token = 'e' * 40
        self.org = 'org-test'
        self.user = 'user-test'
        self.poll_count = 0
        self.last_post_path = None
        self.last_post_body = None
        self.png = _png_bytes()

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/v1/balance':
                if request.headers.get('authorization') != 'Bearer sk-apimart-valid-1234567890':
                    return httpx.Response(401, json={'error': 'unauthorized'})
                return httpx.Response(200, json={
                    'success': True,
                    'remain_balance': 50.0,
                    'remain_credits': 500,
                    'used_balance': 0.0,
                    'used_credits': 0,
                    'unlimited_quota': False,
                })
            if request.url.path in ('/v1/midjourney/generations/imagine', '/v1/midjourney/generations/edits') and request.method == 'POST':
                self.last_post_path = request.url.path
                self.last_post_body = json.loads(request.content.decode('utf-8'))
                return httpx.Response(200, json={'code': 200, 'data': [{'task_id': 'task_mj_001', 'status': 'submitted'}]})
            if request.url.path == '/v1/midjourney/generations/upscale' and request.method == 'POST':
                self.last_upscale_body = json.loads(request.content.decode('utf-8'))
                return httpx.Response(200, json={'code': 200, 'data': [{'task_id': 'task_mj_up_001', 'status': 'submitted'}]})
            if request.url.path == '/v1/tasks/task_mj_up_001' and request.method == 'GET':
                return httpx.Response(200, json={
                    'code': 200,
                    'data': {
                        'task_id': 'task_mj_up_001',
                        'status': 'completed',
                        'result': {'images': ['https://cdn.apimart.ai/output/mj_up_1.png']},
                    },
                })
            if str(request.url) == 'https://cdn.apimart.ai/output/mj_up_1.png':
                return httpx.Response(200, content=_png_bytes((200, 100, 50)), headers={'content-type': 'image/png'})
            if request.url.path == '/v1/tasks/task_mj_001' and request.method == 'GET':
                self.poll_count += 1
                if self.poll_count == 1:
                    return httpx.Response(200, json={'code': 200, 'data': {'task_id': 'task_mj_001', 'status': 'processing'}})
                return httpx.Response(200, json={
                    'code': 200,
                    'data': {
                        'task_id': 'task_mj_001',
                        'status': 'completed',
                        'result': {'images': ['https://cdn.apimart.ai/output/mj_1.png']},
                    },
                })
            if str(request.url) == 'https://cdn.apimart.ai/output/mj_1.png':
                return httpx.Response(200, content=self.png, headers={'content-type': 'image/png'})
            if request.url.path == '/v1/tasks/task_mj_fail_01' and request.method == 'GET':
                return httpx.Response(200, json={
                    'code': 200,
                    'data': {
                        'task_id': 'task_mj_fail_01',
                        'status': 'FAILURE',
                        'fail_reason': 'safety policy triggered',
                    },
                })
            if request.url.path == '/v1/tasks/task_mj_pending_01' and request.method == 'GET':
                return httpx.Response(200, json={
                    'code': 200,
                    'data': {
                        'task_id': 'task_mj_pending_01',
                        'status': 'processing',
                    },
                })
            return httpx.Response(404, json={'error': 'not_found'})

        self.http = httpx.Client(transport=httpx.MockTransport(handler))
        self.service = APIMart(Store(self.db_path, self.key), client=self.http, sleep_fn=lambda _: None)
        self.mgmt = TestClient(create_app(self.service, self.mgmt_token))
        self.exec = TestClient(create_execution(self.service, self.exec_token))
        self.mgmt_headers = {
            'Authorization': f'Bearer {self.mgmt_token}',
            'X-Organization-Id': self.org,
            'X-User-Id': self.user,
        }
        self.exec_headers = {
            'Authorization': f'Bearer {self.exec_token}',
            'X-Organization-Id': self.org,
            'X-Caller-Id': 'image-mcp',
        }

    def tearDown(self):
        self.http.close()
        self._tmp.cleanup()

    def _create_default_account(self, verify=True):
        resp = self.mgmt.post('/v1/accounts', headers=self.mgmt_headers, json={
            'operation_id': 'op-create-1',
            'name': 'APIMart Gold',
            'api_url': 'https://api.apimart.ai',
            'api_key': 'sk-apimart-valid-1234567890',
            'proxy': {'mode': 'direct'},
            'default': True,
            'registration': {'membership_tier': 'Gold'},
        })
        self.assertEqual(resp.status_code, 201, resp.text)
        acc_id = resp.json()['account_id']
        if verify:
            ref = self.mgmt.post(f'/v1/accounts/{acc_id}/refresh', headers=self.mgmt_headers)
            self.assertEqual(ref.status_code, 200, ref.text)
        return acc_id

    def test_health_and_capabilities(self):
        self.assertEqual(__version__, '0.1.10')
        h = self.mgmt.get('/health')
        self.assertEqual(h.status_code, 200)
        self.assertEqual(h.json()['service'], 'apimart-channel')
        self.assertEqual(h.json()['version'], '0.1.10')

        caps = self.exec.get('/v1/capabilities', headers={
            'Authorization': f'Bearer {self.exec_token}',
            'X-Caller-Id': 'image-mcp',
        })
        self.assertEqual(caps.status_code, 200, caps.text)
        body = caps.json()
        self.assertEqual(body['channel_id'], 'apimart')
        self.assertEqual(body['channel_name'], 'APIMart')
        self.assertEqual(body['version'], '0.1.10')
        models = {item['model_id'] for item in body['capabilities']}
        self.assertEqual(models, {'midjourney-v9', 'midjourney-v8.2', 'midjourney-niji-8'})
        v9_caps = [item for item in body['capabilities'] if item['model_id'] == 'midjourney-v9']
        self.assertEqual(len(v9_caps), 1)
        self.assertEqual(v9_caps[0]['operation'], 'image.generate')
        self.assertIn('thinking', v9_caps[0]['parameter_schema']['properties'])

    def test_account_refresh_observes_balance(self):
        acc_id = self._create_default_account(verify=False)
        ref = self.mgmt.post(f'/v1/accounts/{acc_id}/refresh', headers=self.mgmt_headers)
        self.assertEqual(ref.status_code, 200, ref.text)
        body = ref.json()
        self.assertEqual(body['authorization_state'], 'active')
        self.assertEqual(body['balance_status'], 'observed')
        obs = body['account']['gateway_observation']
        self.assertEqual(obs['remaining'], '50.0')
        self.assertEqual(obs['remain_credits'], '500')

    def test_midjourney_v8_2_and_niji_8_execution_and_result(self):
        self._create_default_account()
        res = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-v82-1',
            'task_id': 'task-v82-1',
            'capability': 'image',
            'model_id': 'midjourney-v8.2',
            'budget_limit': '0.20',
            'payload': {'prompt': 'neon cyber alley', 'aspect_ratio': '16:9', 'speed': 'fast'},
        })
        self.assertEqual(res.status_code, 200, res.text)
        call = res.json()
        self.assertEqual(call['state'], 'completed')
        self.assertTrue(call['accepted'])
        self.assertEqual(self.last_post_path, '/v1/midjourney/generations/imagine')
        self.assertEqual(self.last_post_body['version'], '8.2')
        self.assertEqual(self.last_post_body['size'], '16:9')

        out = self.exec.get(f"/v1/calls/{call['call_id']}/result", headers=self.exec_headers)
        self.assertEqual(out.status_code, 200, out.text)
        self.assertEqual(out.json()['image']['mime_type'], 'image/png')

        # Niji 8 with reference image
        self.poll_count = 0
        b64_ref = base64.b64encode(self.png).decode('ascii')
        res2 = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-niji-1',
            'task_id': 'task-niji-1',
            'capability': 'image',
            'model_id': 'midjourney-niji-8',
            'budget_limit': '0.20',
            'payload': {
                'action': 'edit',
                'prompt': 'anime swordsman in sakura wind',
                'images': [{'mime_type': 'image/png', 'data': b64_ref}],
            },
        })
        self.assertEqual(res2.status_code, 200, res2.text)
        self.assertEqual(res2.json()['state'], 'completed')
        self.assertEqual(self.last_post_path, '/v1/midjourney/generations/edits')
        self.assertEqual(self.last_post_body['version'], 'niji 8')
        self.assertEqual(len(self.last_post_body['image_urls']), 1)

    def test_budget_and_unsupported_model_rejections(self):
        self._create_default_account()
        low = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-low-1',
            'task_id': 'task-low-1',
            'capability': 'image',
            'model_id': 'midjourney-v8.2',
            'budget_limit': '0.01',
            'payload': {'prompt': 'too cheap', 'speed': 'fast'},
        })
        self.assertEqual(low.status_code, 409)
        self.assertEqual(low.json()['error'], 'quota_exhausted')

        bad = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-bad-1',
            'task_id': 'task-bad-1',
            'capability': 'image',
            'model_id': 'unknown-model',
            'budget_limit': '0.20',
            'payload': {'prompt': 'test'},
        })
        self.assertEqual(bad.status_code, 400)

    def test_midjourney_advanced_params_and_upscale(self):
        self._create_default_account()
        self.last_upscale_body = None
        res = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-adv-1',
            'task_id': 'task-adv-1',
            'capability': 'image',
            'model_id': 'midjourney-v8.2',
            'budget_limit': '0.20',
            'payload': {
                'prompt': 'cinematic samurai portrait',
                'aspect_ratio': '9:16',
                'speed': 'fast',
                'stylize': 300,
                'chaos': 15,
                'seed': 42,
                'sref': 'https://cdn.example.com/style.png',
                'cref': 'https://cdn.example.com/char.png',
                'cw': 80,
                'upscale': True,
                'upscale_index': 2,
            },
        })
        self.assertEqual(res.status_code, 200, res.text)
        call = res.json()
        self.assertEqual(call['state'], 'completed')
        self.assertEqual(self.last_post_body['stylize'], 300)
        self.assertEqual(self.last_post_body['chaos'], 15)
        self.assertEqual(self.last_post_body['seed'], 42)
        self.assertEqual(self.last_post_body['sref'], 'https://cdn.example.com/style.png')
        self.assertEqual(self.last_post_body['cref'], 'https://cdn.example.com/char.png')
        self.assertIn('--cw 80', self.last_post_body['prompt'])
        self.assertEqual(self.last_upscale_body, {'task_id': 'task_mj_001', 'index': 2, 'speed': 'fast'})
        out = self.exec.get(f"/v1/calls/{call['call_id']}/result", headers=self.exec_headers)
        self.assertEqual(out.status_code, 200, out.text)
        self.assertEqual(base64.b64decode(out.json()['image']['data']), _png_bytes((200, 100, 50)))

    def test_midjourney_v8_2_edit_mode_and_guardrails(self):
        self._create_default_account()
        b64_ref_1 = base64.b64encode(self.png).decode('ascii')
        b64_ref_2 = base64.b64encode(_png_bytes((90, 80, 70))).decode('ascii')
        self.poll_count = 0
        res = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-edit-v82-1',
            'task_id': 'task-edit-v82-1',
            'capability': 'image',
            'model_id': 'midjourney-v8.2',
            'budget_limit': '0.20',
            'payload': {
                'action': 'edit',
                'prompt': 'Keep character from first image in second image seaside background',
                'aspect_ratio': '16:9',
                'speed': 'fast',
                'images': [
                    {'mime_type': 'image/png', 'data': b64_ref_1},
                    {'mime_type': 'image/png', 'data': b64_ref_2},
                ],
                'hd': True,
                'raw': True,
                'negative_prompt': 'blurry, extra fingers',
                'sref': '1234567890',
                'sw': 200,
                'weird': 150,
                'personalize': 'mood_xyz',
            },
        })
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(res.json()['state'], 'completed')
        self.assertEqual(self.last_post_path, '/v1/midjourney/generations/edits')
        self.assertEqual(self.last_post_body['version'], '8.2')
        self.assertEqual(len(self.last_post_body['image_urls']), 2)
        self.assertTrue(self.last_post_body['hd'])
        self.assertTrue(self.last_post_body['raw'])
        self.assertEqual(self.last_post_body['negative_prompt'], 'blurry, extra fingers')
        self.assertEqual(self.last_post_body['sref'], '1234567890')
        self.assertEqual(self.last_post_body['sw'], 200)
        self.assertEqual(self.last_post_body['weird'], 150)
        self.assertEqual(self.last_post_body['personalize'], 'mood_xyz')

        # Guardrail 1: edit mode rejects --draft
        bad_draft = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-edit-draft',
            'task_id': 'task-edit-draft',
            'capability': 'image',
            'model_id': 'midjourney-v8.2',
            'budget_limit': '0.20',
            'payload': {
                'action': 'edit',
                'prompt': 'change lighting --draft',
                'images': [{'mime_type': 'image/png', 'data': b64_ref_1}],
            },
        })
        self.assertEqual(bad_draft.status_code, 400)

        # Guardrail 2: v8.2 rejects --style raw
        bad_style_raw = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-v82-style-raw',
            'task_id': 'task-v82-style-raw',
            'capability': 'image',
            'model_id': 'midjourney-v8.2',
            'budget_limit': '0.20',
            'payload': {
                'action': 'edit',
                'prompt': 'cinematic portrait --style raw',
                'images': [{'mime_type': 'image/png', 'data': b64_ref_1}],
            },
        })
        self.assertEqual(bad_style_raw.status_code, 400)

        # Guardrail 3: niji-8 rejects cref / cw
        bad_niji_cref = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-niji-cref',
            'task_id': 'task-niji-cref',
            'capability': 'image',
            'model_id': 'midjourney-niji-8',
            'budget_limit': '0.20',
            'payload': {
                'action': 'edit',
                'prompt': 'anime hero',
                'images': [{'mime_type': 'image/png', 'data': b64_ref_1}],
                'cref': 'https://cdn.example.com/char.png',
            },
        })
        self.assertEqual(bad_niji_cref.status_code, 400)

    def test_midjourney_v9_thinking_edit_and_guardrails(self):
        self._create_default_account()
        self.poll_count = 0
        res_v9 = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-v9-t2i-1',
            'task_id': 'task-v9-t2i-1',
            'capability': 'image',
            'model_id': 'midjourney-v9',
            'budget_limit': '0.20',
            'payload': {
                'prompt': 'complex diagram of steampunk clockwork with brass labels',
                'aspect_ratio': '16:9',
                'speed': 'fast',
                'raw': True,
                'hd': True,
                'thinking': True,
            },
        })
        self.assertEqual(res_v9.status_code, 200, res_v9.text)
        self.assertEqual(res_v9.json()['state'], 'completed')
        self.assertEqual(self.last_post_path, '/v1/midjourney/generations/imagine')
        self.assertEqual(self.last_post_body['version'], '9')
        self.assertTrue(self.last_post_body['raw'])
        self.assertTrue(self.last_post_body['hd'])
        self.assertIn('--thinking', self.last_post_body['prompt'])

        # Omitted model_id defaults to midjourney-v8.2 on APIMart
        self.poll_count = 0
        res_default = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-default-v82',
            'task_id': 'task-default-v82',
            'capability': 'image',
            'budget_limit': '0.20',
            'payload': {'prompt': 'sunset temple courtyard', 'aspect_ratio': '16:9', 'speed': 'fast'},
        })
        self.assertEqual(res_default.status_code, 200, res_default.text)
        self.assertEqual(self.last_post_body['version'], '8.2')

        # V9 without duplicating inline --thinking on imagine
        self.poll_count = 0
        res_v9_dedup = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-v9-t2i-dedup',
            'task_id': 'task-v9-t2i-dedup',
            'capability': 'image',
            'model_id': 'midjourney-v9',
            'budget_limit': '0.20',
            'payload': {
                'prompt': 'architectural blueprint of clock tower --thinking',
                'aspect_ratio': '16:9',
                'thinking': True,
                'raw': True,
            },
        })
        self.assertEqual(res_v9_dedup.status_code, 200, res_v9_dedup.text)
        self.assertEqual(self.last_post_path, '/v1/midjourney/generations/imagine')
        self.assertEqual(self.last_post_body['version'], '9')
        self.assertEqual(self.last_post_body['prompt'].count('--thinking'), 1)

        # V9 rejects explicit action='edit' (no native V9 Edit Model at launch); omitted model on edit defaults to v8.2
        b64_ref_1 = base64.b64encode(self.png).decode('ascii')
        bad_v9_edit = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-v9-edit-reject',
            'task_id': 'task-v9-edit-reject',
            'capability': 'image',
            'model_id': 'midjourney-v9',
            'budget_limit': '0.20',
            'payload': {
                'action': 'edit',
                'prompt': 'edit jacket color',
                'images': [{'mime_type': 'image/png', 'data': b64_ref_1}],
            },
        })
        self.assertEqual(bad_v9_edit.status_code, 400)

        self.poll_count = 0
        default_edit = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-default-edit-v82',
            'task_id': 'task-default-edit-v82',
            'capability': 'image',
            'model_id': '',
            'budget_limit': '0.20',
            'payload': {
                'action': 'edit',
                'prompt': 'change lighting to golden hour',
                'images': [{'mime_type': 'image/png', 'data': b64_ref_1}],
            },
        })
        self.assertEqual(default_edit.status_code, 200, default_edit.text)
        self.assertEqual(self.last_post_path, '/v1/midjourney/generations/edits')
        self.assertEqual(self.last_post_body['version'], '8.2')

        # V9 rejects legacy --style raw
        bad_v9_style_raw = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-v9-style-raw',
            'task_id': 'task-v9-style-raw',
            'capability': 'image',
            'model_id': 'midjourney-v9',
            'budget_limit': '0.20',
            'payload': {'prompt': 'portrait --style raw'},
        })
        self.assertEqual(bad_v9_style_raw.status_code, 400)

        # V8.2 and Niji 8 reject thinking parameter and inline --thinking
        for idx, legacy_model in enumerate(('midjourney-v8.2', 'midjourney-niji-8')):
            bad_think = self.exec.post('/v1/calls', headers=self.exec_headers, json={
                'idempotency_key': f'idem-no-think-{idx}',
                'task_id': f'task-no-think-{idx}',
                'capability': 'image',
                'model_id': legacy_model,
                'budget_limit': '0.20',
                'payload': {'prompt': 'test scene', 'thinking': True},
            })
            self.assertEqual(bad_think.status_code, 400)

    def test_mcp_metadata_thumbnails_and_lazy_backfill(self):
        self._create_default_account()
        b64_ref = base64.b64encode(_png_bytes((40, 120, 200))).decode('ascii')
        self.poll_count = 0
        res = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-meta-1',
            'task_id': 'task-meta-1',
            'capability': 'image',
            'model_id': 'midjourney-v8.2',
            'budget_limit': '0.20',
            'payload': {
                'action': 'edit',
                'prompt': 'cinematic rainy alley reflection',
                'aspect_ratio': '16:9',
                'speed': 'fast',
                'raw': True,
                'hd': True,
                'stylize': 180,
                'sref': 'https://cdn.example.com/style.png?secret_token=abc123',
                'images': [{'mime_type': 'image/png', 'data': b64_ref}],
            },
        })
        self.assertEqual(res.status_code, 200, res.text)
        call_id = res.json()['call_id']

        searched = self.mgmt.post('/v1/calls/search', headers=self.mgmt_headers, json={
            'model_id': 'midjourney-v8.2',
            'operation': 'edit',
            'source': 'mcp',
            'search': 'rainy alley',
        })
        self.assertEqual(searched.status_code, 200, searched.text)
        items = searched.json()['items']
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(item['call_id'], call_id)
        self.assertEqual(item['prompt'], 'cinematic rainy alley reflection')
        self.assertEqual(item['source'], 'mcp')
        self.assertEqual(item['params']['aspect_ratio'], '16:9')
        self.assertEqual(item['params']['stylize'], 180)
        self.assertTrue(item['params']['raw'])
        self.assertTrue(item['params']['hd'])
        # Query tokens on external sref URLs must never be persisted in params_json
        self.assertEqual(item['params']['sref'], 'https://cdn.example.com/style.png')
        self.assertNotIn('secret_token', json.dumps(item))
        self.assertTrue(item['thumb_data_url'].startswith('data:image/webp;base64,'))
        self.assertEqual(len(item['input_thumbs']), 1)
        self.assertTrue(item['input_thumbs'][0].startswith('data:image/webp;base64,'))

        # Simulate legacy completed record without thumb_data_url and verify lazy backfill
        with self.service.calls.store.connect() as db:
            db.execute('UPDATE channel_calls SET thumb_data_url=NULL WHERE id=?', (call_id,))
            row_before = db.execute('SELECT thumb_data_url FROM channel_calls WHERE id=?', (call_id,)).fetchone()
            self.assertIsNone(row_before['thumb_data_url'])

        backfilled = self.mgmt.post('/v1/calls/search', headers=self.mgmt_headers, json={'limit': 20})
        self.assertEqual(backfilled.status_code, 200, backfilled.text)
        bf_item = next(x for x in backfilled.json()['items'] if x['call_id'] == call_id)
        self.assertTrue(bf_item['thumb_data_url'].startswith('data:image/webp;base64,'))
        with self.service.calls.store.connect() as db:
            row_after = db.execute('SELECT thumb_data_url FROM channel_calls WHERE id=?', (call_id,)).fetchone()
            self.assertEqual(row_after['thumb_data_url'], bf_item['thumb_data_url'])

    def test_studio_inputs_async_submit_guardrails_and_bounded_media(self):
        self._create_default_account()

        # 1. Stage local reference input via POST /v1/calls/inputs
        bad_inp = self.mgmt.post('/v1/calls/inputs', headers=self.mgmt_headers, json={'data_url': 'not-an-image'})
        self.assertEqual(bad_inp.status_code, 400)
        self.assertTrue(re.fullmatch(r'[A-Z][A-Z0-9_]{0,63}', bad_inp.json()['code']))

        ref_data_url = 'data:image/png;base64,' + base64.b64encode(_png_bytes((66, 99, 144))).decode('ascii')
        staged = self.mgmt.post('/v1/calls/inputs', headers=self.mgmt_headers, json={'data_url': ref_data_url})
        self.assertEqual(staged.status_code, 200, staged.text)
        input_id = staged.json()['input_id']
        self.assertTrue(staged.json()['thumb_data_url'].startswith('data:image/webp;base64,'))

        # 2. Guardrails on POST /v1/calls/submit: edit mode rejects midjourney-v9, v8.2 rejects thinking
        bad_v9_edit = self.mgmt.post('/v1/calls/submit', headers=self.mgmt_headers, json={
            'operation_id': 'ui-op-bad-v9-edit',
            'model_id': 'midjourney-v9',
            'action': 'edit',
            'prompt': 'relight scene',
            'inputs': [{'input_id': input_id}],
        })
        self.assertEqual(bad_v9_edit.status_code, 400, bad_v9_edit.text)
        self.assertEqual(bad_v9_edit.json()['code'], 'CAPABILITY_NOT_SUPPORTED')

        bad_v82_think = self.mgmt.post('/v1/calls/submit', headers=self.mgmt_headers, json={
            'operation_id': 'ui-op-bad-think',
            'model_id': 'midjourney-v8.2',
            'action': 'generate',
            'prompt': 'clockwork tower',
            'params': {'thinking': True},
        })
        self.assertEqual(bad_v82_think.status_code, 400, bad_v82_think.text)
        self.assertEqual(bad_v82_think.json()['code'], 'UNSUPPORTED_PARAMETER')

        # 3. Async submit returns 202 queued and finishes in background
        self.poll_count = 0
        sub = self.mgmt.post('/v1/calls/submit', headers=self.mgmt_headers, json={
            'operation_id': 'ui-op-edit-1',
            'model_id': 'midjourney-v8.2',
            'action': 'edit',
            'prompt': 'cinematic teal and orange night grading on @底图',
            'params': {'aspect_ratio': '16:9', 'speed': 'fast', 'raw': True, 'hd': True, 'stylize': 120},
            'inputs': [{'input_id': input_id}],
        })
        self.assertEqual(sub.status_code, 202, sub.text)
        sub_body = sub.json()
        call_id = sub_body['call_id']
        task_id = sub_body['task_id']
        self.assertIn(sub_body['state'], {'queued', 'in_progress', 'completed'})

        # Poll /v1/calls/search until background worker completes
        completed_item = None
        for _ in range(80):
            s = self.mgmt.post('/v1/calls/search', headers=self.mgmt_headers, json={'source': 'studio_ui'})
            self.assertEqual(s.status_code, 200, s.text)
            found = [x for x in s.json()['items'] if x['call_id'] == call_id]
            if found and found[0]['state'] == 'completed':
                completed_item = found[0]
                break
            time.sleep(0.02)
        self.assertIsNotNone(completed_item, 'Async studio_ui submit did not complete in time')
        self.assertEqual(completed_item['source'], 'studio_ui')
        self.assertEqual(completed_item['operation'], 'edit')
        self.assertTrue(completed_item['thumb_data_url'].startswith('data:image/webp;base64,'))
        self.assertEqual(len(completed_item['input_thumbs']), 1)

        # 4. Chain a second edit referencing source_call_id directly
        self.poll_count = 0
        sub2 = self.mgmt.post('/v1/calls/submit', headers=self.mgmt_headers, json={
            'operation_id': 'ui-op-edit-chain-2',
            'model_id': 'midjourney-niji-8',
            'action': 'edit',
            'prompt': 'turn into anime cel shading',
            'params': {'aspect_ratio': '2:3', 'speed': 'relax'},
            'inputs': [{'source_call_id': call_id}],
        })
        self.assertEqual(sub2.status_code, 202, sub2.text)
        call_id_2 = sub2.json()['call_id']
        done2 = False
        for _ in range(80):
            s2 = self.mgmt.post('/v1/calls/search', headers=self.mgmt_headers, json={'source': 'studio_ui'})
            found2 = [x for x in s2.json()['items'] if x['call_id'] == call_id_2]
            if found2 and found2[0]['state'] == 'completed':
                done2 = True
                break
            time.sleep(0.02)
        self.assertTrue(done2)

        # 5. Media read for normal output and input preview (by call_id and task_id)
        media_out = self.mgmt.post('/v1/calls/media', headers=self.mgmt_headers, json={
            'call_id': task_id,
            'kind': 'output',
        })
        self.assertEqual(media_out.status_code, 200, media_out.text)
        self.assertEqual(media_out.json()['call_id'], call_id)
        self.assertTrue(media_out.json()['data_url'].startswith('data:image/png;base64,'))

        media_in = self.mgmt.post('/v1/calls/media', headers=self.mgmt_headers, json={
            'call_id': call_id,
            'kind': 'input',
            'idx': 0,
        })
        self.assertEqual(media_in.status_code, 200, media_in.text)
        self.assertTrue(media_in.json()['data_url'].startswith('data:image/webp;base64,'))

        # 6. Oversized output image (> 2.7 MB base64) is automatically bounded < 3.6 MiB JSON
        noisy = Image.frombytes('RGB', (1600, 1600), os.urandom(1600 * 1600 * 3))
        big_buf = io.BytesIO()
        noisy.save(big_buf, format='PNG', compress_level=0)
        big_raw = big_buf.getvalue()
        big_b64 = base64.b64encode(big_raw).decode('ascii')
        self.assertGreater(len(big_b64), 2_800_000)
        big_payload = {'mime_type': 'image/png', 'data': big_b64, 'width': 1600, 'height': 1600}
        encrypted_big = self.service.calls.store.cipher.encrypt(json.dumps(big_payload).encode('utf-8'))
        with self.service.calls.store.connect() as db:
            db.execute('UPDATE channel_results SET ciphertext=? WHERE call_id=?', (encrypted_big, call_id))

        bounded_resp = self.mgmt.post('/v1/calls/media', headers=self.mgmt_headers, json={
            'call_id': call_id,
            'kind': 'output',
        })
        self.assertEqual(bounded_resp.status_code, 200, bounded_resp.text)
        self.assertLess(len(bounded_resp.content), 3_600_000)
        bounded_body = bounded_resp.json()
        self.assertEqual(bounded_body['mime_type'], 'image/webp')
        self.assertTrue(bounded_body['data_url'].startswith('data:image/webp;base64,'))
        self.assertLessEqual(len(bounded_body['data_url']), 2_700_000)

    def test_works_cleanup_gallery_hidden_recovery_and_ledger_integrity(self):
        self._create_default_account()

        # Validation guardrails on POST /v1/calls/cleanup
        bad_empty = self.mgmt.post('/v1/calls/cleanup', headers=self.mgmt_headers, json={'items': []})
        self.assertEqual(bad_empty.status_code, 400)
        self.assertEqual(bad_empty.json()['code'], 'INVALID_CLEANUP_REQUEST')

        bad_kind = self.mgmt.post('/v1/calls/cleanup', headers=self.mgmt_headers, json={
            'items': [{'task_id': 'task-x', 'kind': 'completed'}],
        })
        self.assertEqual(bad_kind.status_code, 400)
        self.assertEqual(bad_kind.json()['code'], 'INVALID_CLEANUP_REQUEST')

        bad_dup = self.mgmt.post('/v1/calls/cleanup', headers=self.mgmt_headers, json={
            'items': [
                {'task_id': 'task-dup', 'kind': 'failed'},
                {'task_id': 'task-dup', 'kind': 'failed'},
            ],
        })
        self.assertEqual(bad_dup.status_code, 400)
        self.assertEqual(bad_dup.json()['code'], 'INVALID_CLEANUP_REQUEST')

        # 1. Create a normal completed call
        self.poll_count = 0
        ok_res = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-clean-ok-1',
            'task_id': 'task-clean-ok-1',
            'capability': 'image',
            'model_id': 'midjourney-v8.2',
            'budget_limit': '0.20',
            'payload': {'prompt': 'emerald forest waterfall', 'aspect_ratio': '16:9', 'speed': 'fast'},
        })
        self.assertEqual(ok_res.status_code, 200, ok_res.text)
        ok_call_id = ok_res.json()['call_id']

        # 2. Seed deterministic records covering failed, recoverable-with-output, stale queued, and acceptance_unknown
        stale_created = (datetime.now(UTC) - timedelta(minutes=45)).isoformat()
        row_failed, _ = self.service.calls.reserve(
            self.org, 'studio:user-test', 'op-clean-fail-1', 'task-clean-fail-1',
            'midjourney-v8.2', {'prompt': 'failed sunset'}, None, '0.20',
            source='studio_ui', initial_state='queued',
        )
        self.service.execution.finish(
            row_failed['id'], None, reason_code='upstream_failed', error_detail='upstream timeout',
        )

        # Record marked failed in channel_calls, but channel_results actually has an output image -> must recover, never hide
        self.poll_count = 0
        has_img_res = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-clean-recover-local',
            'task_id': 'task-clean-recover-local',
            'capability': 'image',
            'model_id': 'midjourney-v8.2',
            'budget_limit': '0.20',
            'payload': {'prompt': 'recoverable local artifact', 'aspect_ratio': '1:1', 'speed': 'fast'},
        })
        self.assertEqual(has_img_res.status_code, 200)
        recover_local_id = has_img_res.json()['call_id']

        # Stale queued without provider_request_id predating process start (> 30m)
        row_stale_q, _ = self.service.calls.reserve(
            self.org, 'studio:user-test', 'op-clean-stale-q', 'task-clean-stale-q',
            'midjourney-v8.2', {'prompt': 'stale queued before restart'}, None, '0.20',
            source='studio_ui', initial_state='queued',
        )

        # acceptance_unknown with upstream completed task_mj_001 -> recover image from upstream
        row_unk_ok, _ = self.service.calls.reserve(
            self.org, 'image-mcp', 'op-clean-unk-ok', 'task-clean-unk-ok',
            'midjourney-v8.2', {'prompt': 'unknown but completed upstream'}, None, '0.20',
            source='mcp', initial_state='acceptance_unknown',
        )

        # acceptance_unknown with upstream failed task_mj_fail_01 -> transition to failed & hide
        row_unk_fail, _ = self.service.calls.reserve(
            self.org, 'image-mcp', 'op-clean-unk-fail', 'task-clean-unk-fail',
            'midjourney-v8.2', {'prompt': 'unknown and failed upstream'}, None, '0.20',
            source='mcp', initial_state='acceptance_unknown',
        )

        # acceptance_unknown without provider_request_id -> unconfirmable, must be kept
        row_unk_keep, _ = self.service.calls.reserve(
            self.org, 'image-mcp', 'op-clean-unk-keep', 'task-clean-unk-keep',
            'midjourney-v8.2', {'prompt': 'unknown without provider id'}, None, '0.20',
            source='mcp', initial_state='acceptance_unknown',
        )

        with self.service.calls.store.connect() as db:
            db.execute(
                "UPDATE channel_calls SET budget_amount='0.056', settlement_amount='0.056', settlement_source='provider' WHERE id=?",
                (ok_call_id,),
            )
            db.execute(
                "UPDATE channel_calls SET budget_amount='0.056', settlement_amount='0.012', settlement_source='provider' WHERE id=?",
                (row_failed['id'],),
            )
            db.execute(
                "UPDATE channel_calls SET state='failed', thumb_data_url=NULL, reason_code='upstream_timeout' WHERE id=?",
                (recover_local_id,),
            )
            db.execute(
                "UPDATE channel_calls SET created_at=?, updated_at=? WHERE id=?",
                (stale_created, stale_created, row_stale_q['id']),
            )
            db.execute(
                "UPDATE channel_calls SET provider_request_id='task_mj_001' WHERE id=?",
                (row_unk_ok['id'],),
            )
            db.execute(
                "UPDATE channel_calls SET provider_request_id='task_mj_fail_01' WHERE id=?",
                (row_unk_fail['id'],),
            )

        # Before cleanup: gallery search (exclude_hidden=True) sees all 7 records with accurate cleanup_kind
        pre_gallery = self.mgmt.post('/v1/calls/search', headers=self.mgmt_headers, json={'exclude_hidden': True})
        self.assertEqual(pre_gallery.status_code, 200, pre_gallery.text)
        pre_map = {item['call_id']: item for item in pre_gallery.json()['items']}
        self.assertEqual(pre_gallery.json()['total'], 7)
        self.assertEqual(pre_map[ok_call_id]['cleanup_kind'], '')
        self.assertEqual(pre_map[row_failed['id']]['cleanup_kind'], 'failed')
        self.assertEqual(pre_map[recover_local_id]['cleanup_kind'], 'failed')
        self.assertEqual(pre_map[row_stale_q['id']]['cleanup_kind'], 'review')
        self.assertEqual(pre_map[row_unk_ok['id']]['cleanup_kind'], 'review')
        self.assertEqual(pre_map[row_unk_fail['id']]['cleanup_kind'], 'review')
        self.assertEqual(pre_map[row_unk_keep['id']]['cleanup_kind'], 'review')

        # Active background task must NOT be interrupted or hidden during review cleanup
        self.service.execution.mark_active(row_stale_q['id'])
        try:
            active_clean = self.mgmt.post('/v1/calls/cleanup', headers=self.mgmt_headers, json={
                'items': [{'task_id': 'task-clean-stale-q', 'kind': 'review'}],
            })
            self.assertEqual(active_clean.status_code, 200, active_clean.text)
            self.assertEqual(active_clean.json(), {'schema_version': 1, 'recovered': 0, 'removed': 0, 'kept': 1})
        finally:
            self.service.execution.unmark_active(row_stale_q['id'])

        # Execute full batch cleanup across failed & review items (ensure poll_count >= 2 so task_mj_001 returns completed)
        self.poll_count = 2
        clean_resp = self.mgmt.post('/v1/calls/cleanup', headers=self.mgmt_headers, json={
            'items': [
                {'task_id': 'task-clean-fail-1', 'kind': 'failed'},
                {'call_id': recover_local_id, 'kind': 'failed'},
                {'task_id': 'task-clean-stale-q', 'kind': 'review'},
                {'call_id': row_unk_ok['id'], 'kind': 'review'},
                {'task_id': 'task-clean-unk-fail', 'kind': 'review'},
                {'task_id': 'task-clean-unk-keep', 'kind': 'review'},
            ],
        })
        self.assertEqual(clean_resp.status_code, 200, clean_resp.text)
        # Expected:
        # - recover_local_id -> recovered (1)
        # - row_unk_ok -> recovered from upstream GET /v1/tasks/task_mj_001 (2)
        # - row_failed -> removed/hidden (1)
        # - row_stale_q -> closed as failed & removed/hidden (2)
        # - row_unk_fail -> confirmed FAILURE upstream & removed/hidden (3)
        # - row_unk_keep -> kept unhidden (1)
        self.assertEqual(clean_resp.json(), {
            'schema_version': 1,
            'recovered': 2,
            'removed': 3,
            'kept': 1,
        })

        # After cleanup: gallery view (exclude_hidden=True) returns ONLY the 4 unhidden records (3 completed + 1 kept review)
        post_gallery = self.mgmt.post('/v1/calls/search', headers=self.mgmt_headers, json={'exclude_hidden': True})
        self.assertEqual(post_gallery.status_code, 200, post_gallery.text)
        self.assertEqual(post_gallery.json()['total'], 4)
        gallery_map = {item['call_id']: item for item in post_gallery.json()['items']}
        self.assertEqual(set(gallery_map), {ok_call_id, recover_local_id, row_unk_ok['id'], row_unk_keep['id']})
        self.assertEqual(gallery_map[recover_local_id]['state'], 'completed')
        self.assertFalse(gallery_map[recover_local_id]['gallery_hidden'])
        self.assertTrue(gallery_map[recover_local_id]['thumb_data_url'].startswith('data:image/webp;base64,'))
        self.assertEqual(gallery_map[row_unk_ok['id']]['state'], 'completed')
        self.assertTrue(gallery_map[row_unk_ok['id']]['thumb_data_url'].startswith('data:image/webp;base64,'))
        self.assertEqual(gallery_map[row_unk_keep['id']]['state'], 'acceptance_unknown')
        self.assertEqual(gallery_map[row_unk_keep['id']]['cleanup_kind'], 'review')

        # Ledger view (without exclude_hidden) MUST still return all 7 records and full budget/settlement totals!
        ledger = self.mgmt.post('/v1/calls/search', headers=self.mgmt_headers, json={'limit': 50, 'offset': 0})
        self.assertEqual(ledger.status_code, 200, ledger.text)
        ledger_body = ledger.json()
        self.assertEqual(ledger_body['total'], 7)
        self.assertEqual(ledger_body['summary']['task_count'], 7)
        self.assertEqual(ledger_body['summary']['budget']['amount'], '0.112')
        self.assertEqual(ledger_body['summary']['settlement']['amount'], '0.068')
        ledger_map = {item['call_id']: item for item in ledger_body['items']}
        self.assertTrue(ledger_map[row_failed['id']]['gallery_hidden'])
        self.assertEqual(ledger_map[row_failed['id']]['cleanup_kind'], '')
        self.assertEqual(ledger_map[row_failed['id']]['settlement']['amount'], '0.012')
        self.assertEqual(ledger_map[row_failed['id']]['reason_code'], 'upstream_failed')
        self.assertTrue(ledger_map[row_stale_q['id']]['gallery_hidden'])
        self.assertEqual(ledger_map[row_stale_q['id']]['state'], 'failed')
        self.assertEqual(ledger_map[row_stale_q['id']]['reason_code'], 'upstream_failed')
        self.assertTrue(ledger_map[row_unk_fail['id']]['gallery_hidden'])
        self.assertEqual(ledger_map[row_unk_fail['id']]['state'], 'failed')
        self.assertEqual(ledger_map[row_unk_fail['id']]['reason_code'], 'image_safety')

    def test_dashboard_assets_build_and_internal_endpoints(self):
        repo_root = Path(__file__).resolve().parents[1]
        source_dir = repo_root / 'dashboard'
        out_dir = Path(self._tmp.name) / 'built-dashboard'
        decl = build_dashboard(source_dir, out_dir, __version__)
        self.assertEqual(decl['appId'], 'apimart')
        self.assertEqual(decl['appVersion'], '0.1.10')
        assets = DashboardAssets(out_dir, version='0.1.10')
        self.assertIn('index.html', assets.files)

        old_env = os.environ.get('APIMART_DASHBOARD_DIR')
        os.environ['APIMART_DASHBOARD_DIR'] = str(out_dir)
        try:
            client = TestClient(create_app(self.service, self.mgmt_token))
            auth_only = {'Authorization': f'Bearer {self.mgmt_token}'}
            d_resp = client.get('/internal/dashboard-declaration', headers=auth_only)
            self.assertEqual(d_resp.status_code, 200, d_resp.text)
            self.assertEqual(d_resp.json()['appVersion'], '0.1.10')

            i_resp = client.get('/internal/dashboard-index', headers=auth_only)
            self.assertEqual(i_resp.status_code, 200, i_resp.text)
            files_map = i_resp.json()['files']
            self.assertIn('index.html', files_map)

            html_resp = client.get('/internal/dashboard/index.html', headers=auth_only)
            self.assertEqual(html_resp.status_code, 200)
            html_text = html_resp.content.decode('utf-8')
            self.assertIn('我的作品', html_text)
            self.assertIn('创建与编辑', html_text)
            self.assertIn('渠道管理', html_text)
            self.assertIn('cleanup-dialog', html_text)
            self.assertIn('清理任务', html_text)
            for asset_path in files_map:
                a_resp = client.get(f'/internal/dashboard/{asset_path}', headers=auth_only)
                self.assertEqual(a_resp.status_code, 200)
        finally:
            if old_env is None:
                os.environ.pop('APIMART_DASHBOARD_DIR', None)
            else:
                os.environ['APIMART_DASHBOARD_DIR'] = old_env


if __name__ == '__main__':
    unittest.main()
