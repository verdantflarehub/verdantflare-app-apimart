import base64
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

import httpx
from PIL import Image
from starlette.testclient import TestClient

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
        h = self.mgmt.get('/health')
        self.assertEqual(h.status_code, 200)
        self.assertEqual(h.json()['service'], 'apimart-channel')

        caps = self.exec.get('/v1/capabilities', headers={
            'Authorization': f'Bearer {self.exec_token}',
            'X-Caller-Id': 'image-mcp',
        })
        self.assertEqual(caps.status_code, 200, caps.text)
        body = caps.json()
        self.assertEqual(body['channel_id'], 'apimart')
        self.assertEqual(body['channel_name'], 'APIMart')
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


if __name__ == '__main__':
    unittest.main()
