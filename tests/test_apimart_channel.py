import base64
from datetime import datetime, timedelta, UTC
from email.parser import BytesParser
from email.policy import default as default_email_policy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
import re
import tempfile
import threading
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
        self.service = APIMart(Store(self.db_path, self.key), client=self.http, sleep_fn=lambda _: None, allow_local_submit_fallback=True)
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

    def test_failed_style_upload_releases_reservation(self):
        self._create_default_account()
        res = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'style-failure', 'task_id': 'style-failure',
            'capability': 'image', 'model_id': 'midjourney-v8.2',
            'payload': {'prompt': 'cloud', 'style_images': [{
                'mime_type': 'image/png', 'data': base64.b64encode(self.png).decode(), 'weight': 30}]}})
        self.assertEqual(res.status_code, 200, res.text)
        with Store(self.db_path, self.key).connect() as db:
            row = db.execute('SELECT state, accepted, reservation_amount, diagnostic_code FROM channel_calls WHERE id=?',
                             (res.json()['call_id'],)).fetchone()
        self.assertEqual(tuple(row), ('rejected', 0, '0', 'style_upload_failed'))
        self.assertIsNone(self.last_post_path)

    def test_health_and_capabilities(self):
        self.assertEqual(__version__, '0.1.24')
        h = self.mgmt.get('/health')
        self.assertEqual(h.status_code, 200)
        self.assertEqual(h.json()['service'], 'apimart-channel')
        self.assertEqual(h.json()['version'], '0.1.24')

        caps = self.exec.get('/v1/capabilities', headers={
            'Authorization': f'Bearer {self.exec_token}',
            'X-Caller-Id': 'image-mcp',
        })
        self.assertEqual(caps.status_code, 200, caps.text)
        body = caps.json()
        self.assertEqual(body['channel_id'], 'apimart')
        self.assertEqual(body['channel_name'], 'APIMart')
        self.assertEqual(body['version'], '0.1.24')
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

    def test_poll_timeout_preserves_accepted_task_for_recovery(self):
        from unittest.mock import patch
        self._create_default_account()
        request = {
            'idempotency_key': 'poll-timeout', 'task_id': 'timeout-image',
            'capability': 'image', 'model_id': 'midjourney-v8.2',
            'payload': {'prompt': 'bridge', 'speed': 'fast'},
        }
        send = self.http.send
        methods = []

        def interrupt_poll(req, **kwargs):
            methods.append(req.method)
            if req.method == 'GET':
                raise httpx.ReadTimeout('test')
            response = send(req, **kwargs)
            response.headers['x-request-id'] = 'req_diagnostic'
            return response

        with patch.object(self.http, 'send', side_effect=interrupt_poll):
            response = self.exec.post('/v1/calls', headers=self.exec_headers, json=request)
            self.assertEqual(response.status_code, 200)
            call = response.json()
            self.assertEqual((call['state'], call['accepted']), ('in_progress', True))
            retry = self.exec.post('/v1/calls', headers=self.exec_headers, json=request)
            self.assertEqual(retry.json()['call_id'], call['call_id'])
            self.assertEqual(methods, ['POST', 'GET'])
        cid = call['call_id']
        row = self.service.calls.get(self.org, cid)
        self.assertEqual(row['provider_request_id'], 'task_mj_001')
        self.assertEqual(row['diagnostic_code'], 'upstream_timeout')
        with self.service.calls.store.connect() as db:
            db.execute("UPDATE channel_calls SET created_at='2025-01-01T00:00:00+00:00' WHERE id=?", (cid,))
        self.poll_count = 1
        recovered = self.service.execution.cleanup_calls(self.org, [{'kind': 'review', 'call_id': cid}])
        self.assertEqual(recovered['recovered'], 1)
        after = self.service.calls.get(self.org, cid)
        self.assertEqual(after['state'], 'completed')
        for key in ('account_id', 'digest', 'provider_request_id', 'reservation_amount', 'settlement_amount'):
            self.assertEqual(row[key], after[key])

    def test_midjourney_v8_2_and_niji_8_execution_and_result(self):
        self._create_default_account()
        res = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-v82-1',
            'task_id': 'task-v82-1',
            'capability': 'image',
            'model_id': 'midjourney-v8.2',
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
        self.assertEqual(len(out.json()['images']), 1)
        self.assertNotIn('images', out.json()['image'])

        # Niji 8 with reference image
        self.poll_count = 0
        b64_ref = base64.b64encode(self.png).decode('ascii')
        res2 = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-niji-1',
            'task_id': 'task-niji-1',
            'capability': 'image',
            'model_id': 'midjourney-niji-8',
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

    def test_midjourney_four_image_result_exposes_top_level_images(self):
        four_pngs = [
            _png_bytes((10, 20, 30)),
            _png_bytes((40, 50, 60)),
            _png_bytes((70, 80, 90)),
            _png_bytes((100, 110, 120)),
        ]
        urls = [f'https://cdn.apimart.ai/output/mj_quad_{i}.png' for i in range(1, 5)]

        def quad_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == '/v1/balance':
                return httpx.Response(200, json={'success': True, 'remain_balance': 50.0, 'remain_credits': 500})
            if request.url.path == '/v1/midjourney/generations/imagine' and request.method == 'POST':
                return httpx.Response(200, json={'code': 200, 'data': [{'task_id': 'task_mj_quad', 'status': 'submitted'}]})
            if request.url.path == '/v1/tasks/task_mj_quad' and request.method == 'GET':
                return httpx.Response(200, json={
                    'code': 200,
                    'data': {
                        'task_id': 'task_mj_quad',
                        'status': 'completed',
                        'result': {'images': [{'url': urls}]},
                    },
                })
            for idx, url in enumerate(urls):
                if str(request.url) == url:
                    return httpx.Response(200, content=four_pngs[idx], headers={'content-type': 'image/png'})
            return httpx.Response(404, json={'error': 'not_found'})

        tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(tmp_dir.cleanup)
        client = httpx.Client(transport=httpx.MockTransport(quad_handler))
        self.addCleanup(client.close)
        svc = APIMart(Store(str(Path(tmp_dir.name) / 'quad.sqlite3'), self.key), client=client, sleep_fn=lambda _: None, allow_local_submit_fallback=True)
        mgmt = TestClient(create_app(svc, self.mgmt_token))
        exec_cli = TestClient(create_execution(svc, self.exec_token))
        created = mgmt.post('/v1/accounts', headers=self.mgmt_headers, json={
            'operation_id': 'op-quad-acc',
            'name': 'APIMart Quad',
            'api_url': 'https://api.apimart.ai',
            'api_key': 'sk-apimart-valid-1234567890',
            'proxy': {'mode': 'direct'},
            'default': True,
        })
        self.assertEqual(created.status_code, 201, created.text)
        acc_id = created.json()['account_id']
        self.assertEqual(mgmt.post(f'/v1/accounts/{acc_id}/refresh', headers=self.mgmt_headers).status_code, 200)

        res = exec_cli.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-quad-1',
            'task_id': 'task-quad-1',
            'capability': 'image',
            'model_id': 'midjourney-v8.2',
            'payload': {'prompt': 'four seasons landscape', 'aspect_ratio': '16:9', 'speed': 'fast'},
        })
        self.assertEqual(res.status_code, 200, res.text)
        call = res.json()
        self.assertEqual(call['state'], 'completed')

        out = exec_cli.get(f"/v1/calls/{call['call_id']}/result", headers=self.exec_headers)
        self.assertEqual(out.status_code, 200, out.text)
        body = out.json()
        self.assertEqual(len(body['images']), 4)
        self.assertNotIn('images', body['image'])
        self.assertEqual([base64.b64decode(item['data']) for item in body['images']], four_pngs)
        self.assertEqual(base64.b64decode(body['image']['data']), four_pngs[0])

    def test_legacy_digest_and_account_limit(self):
        import hashlib
        import json
        self._create_default_account()
        calls = self.service.calls
        with calls.store.connect() as db:
            db.execute("UPDATE channel_accounts SET registration_json=?",
                       (json.dumps({"budget_limit": "0.001", "concurrent_limit": 2}),))
        args = (self.org, "image-mcp", "op-legacy", "task-legacy", "midjourney-v8.2", {"prompt": "x"}, None)
        row, fresh = calls.reserve(*args, "0.20")
        self.assertTrue(fresh)
        old = json.dumps([*args[3:], "0.20", "generate"], sort_keys=True, separators=(",", ":"))
        with calls.store.connect() as db:
            db.execute("UPDATE channel_calls SET digest=? WHERE id=?",
                       (hashlib.sha256(old.encode()).hexdigest(), row["id"]))
        previous, fresh = calls.reserve(*args, "0.056")
        self.assertFalse(fresh)
        self.assertEqual(row["id"], previous["id"])

    def test_read_only_budget(self):
        for speed, amount in [('relax', '0.082'), ('fast', '0.112'), ('turbo', '0.224')]:
            reply = self.exec.post('/v1/budget', headers=self.exec_headers, json={
                'model_id': 'midjourney-v8.2', 'speed': speed, 'count': 2})
            self.assertEqual(reply.json(), dict(unit='USD', amount=amount, speed=speed, count=2))
        self.assertEqual(self.exec.post('/v1/budget', json={}).status_code, 401)
        with self.service.calls.store.connect() as db:
            self.assertEqual(db.execute('SELECT count(*) FROM channel_calls').fetchone()[0], 0)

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
        self.assertEqual(low.status_code, 422)
        self.assertEqual(low.json()['error'], 'unsupported_parameter')

        bad = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-bad-1',
            'task_id': 'task-bad-1',
            'capability': 'image',
            'model_id': 'unknown-model',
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
                'iw': 2.75,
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
        self.assertEqual(self.last_post_body['iw'], 2.75)
        self.assertEqual(self.last_post_body['weird'], 150)
        self.assertEqual(self.last_post_body['personalize'], 'mood_xyz')

        # Guardrail 1: edit mode rejects --draft
        bad_draft = self.exec.post('/v1/calls', headers=self.exec_headers, json={
            'idempotency_key': 'idem-edit-draft',
            'task_id': 'task-edit-draft',
            'capability': 'image',
            'model_id': 'midjourney-v8.2',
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
        self.assertEqual(decl['appVersion'], '0.1.24')
        assets = DashboardAssets(out_dir, version='0.1.24')
        self.assertIn('index.html', assets.files)

        old_env = os.environ.get('APIMART_DASHBOARD_DIR')
        os.environ['APIMART_DASHBOARD_DIR'] = str(out_dir)
        try:
            client = TestClient(create_app(self.service, self.mgmt_token))
            auth_only = {'Authorization': f'Bearer {self.mgmt_token}'}
            d_resp = client.get('/internal/dashboard-declaration', headers=auth_only)
            self.assertEqual(d_resp.status_code, 200, d_resp.text)
            self.assertEqual(d_resp.json()['appVersion'], '0.1.24')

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
            self.assertIn('id="popMore"', html_text)
            self.assertIn('id="projectIdInput"', html_text)
            self.assertIn('所属项目', html_text)
            for asset_path in files_map:
                a_resp = client.get(f'/internal/dashboard/{asset_path}', headers=auth_only)
                self.assertEqual(a_resp.status_code, 200)
        finally:
            if old_env is None:
                os.environ.pop('APIMART_DASHBOARD_DIR', None)
            else:
                os.environ['APIMART_DASHBOARD_DIR'] = old_env

    def test_image_mcp_ssot_prompt_recovery_media_cleanup_upload_submit_and_ledger_isolation(self):
        acc_id = self._create_default_account()

        # Seed local SQLite calls simulating pre-v0.1.9 historical billing records (NULL prompt!)
        row_hist, _ = self.service.calls.reserve(
            self.org, 'image-mcp', 'op-hist-001', 'imgtask-hist001',
            'midjourney-v8.2', {'prompt': 'placeholder', 'speed': 'fast'}, acc_id, '0.20',
            source='mcp', initial_state='acceptance_unknown',
        )
        row_ledger_only, _ = self.service.calls.reserve(
            self.org, 'image-mcp', 'op-ledger-only', 'imgtask-ledger999',
            'midjourney-v9', {'prompt': 'local billing row', 'speed': 'turbo'}, acc_id, '0.20',
            source='mcp', initial_state='acceptance_unknown',
        )
        with self.service.calls.store.connect() as db:
            db.execute(
                "UPDATE channel_calls SET state='completed', accepted=1, prompt=NULL, "
                "budget_amount='0.056', settlement_amount='0.056', settlement_source='provider' "
                "WHERE id=?",
                (row_hist['id'],),
            )
            db.execute(
                "UPDATE channel_calls SET state='completed', accepted=1, "
                "budget_amount='0.112', settlement_amount='0.112', settlement_source='provider' "
                "WHERE id=?",
                (row_ledger_only['id'],),
            )

        thumb_buf = io.BytesIO()
        Image.new('RGB', (32, 20), color=(20, 160, 110)).save(thumb_buf, format='WEBP', quality=82)
        thumb_webp_bytes = thumb_buf.getvalue()
        full_png_bytes = _png_bytes((15, 88, 175))

        noisy_big = Image.frombytes('RGB', (1650, 1650), os.urandom(1650 * 1650 * 3))
        big_buf = io.BytesIO()
        noisy_big.save(big_buf, format='PNG', compress_level=0)
        oversized_png_bytes = big_buf.getvalue()
        self.assertGreater(len(oversized_png_bytes), 2_850_000)

        imcp_token = 'imcp-secret-bearer-token-9876543210'
        state = {
            'requests': [],
            'uploads': [],
            'created_tasks': [],
            'cleanup_calls': [],
            'apimart_empty': False,
            'tasks': {
                'imgtask-hist001': {
                    'task_id': 'imgtask-hist001',
                    'project_id': 'proj-drama-001',
                    'idempotency_key': 'idem-hist-001',
                    'engine': 'apimart',
                    'status': 'completed',
                    'model': 'midjourney-v8.2',
                    'artifact_id': 'art_out_hist001',
                    'prompt_preview': 'short preview...',
                    'created_at': '2026-12-14T10:00:00+00:00',
                    'updated_at': '2026-12-14T10:00:28+00:00',
                    'duration_seconds': 28.4,
                    'request_params': {
                        'action': 'edit',
                        'prompt': '恢复自 Image MCP 的完整电影级长提示词：雨夜霓虹巷道中的赛博武士，35mm 变形宽银幕镜头',
                        'model': 'midjourney-v8.2',
                        'aspect_ratio': '16:9',
                        'speed': 'fast',
                        'stylize': 250,
                        'chaos': 10,
                        'weird': 50,
                        'seed': 12345,
                        'negative_prompt': 'watermark, text',
                        'sref': 'https://cdn.example.com/ref.png?sig=secret999',
                        'sw': 180,
                        'personalize': 'p_code_01',
                        'raw': True,
                        'hd': True,
                        'thinking': False,
                        'source_artifact_id': 'art_src_base01',
                        'reference_artifact_ids': ['art_ref_extra02'],
                    },
                    'outputs': [{'artifact_id': 'art_out_hist001', 'output_index': 0}],
                },
                'imgtask-review002': {
                    'task_id': 'imgtask-review002',
                    'project_id': 'proj-drama-001',
                    'idempotency_key': 'idem-rev-002',
                    'engine': 'apimart',
                    'status': 'running',
                    'phase': 'submission_unknown',
                    'model': 'midjourney-v9',
                    'artifact_id': None,
                    'created_at': '2026-12-14T11:00:00+00:00',
                    'updated_at': '2026-12-14T11:35:00+00:00',
                    'request_params': {
                        'action': 'generate',
                        'prompt': '蒸汽朋克钟楼剖面工程图',
                        'aspect_ratio': '3:2',
                        'thinking': True,
                    },
                },
                'imgtask-fail003': {
                    'task_id': 'imgtask-fail003',
                    'project_id': 'proj-drama-001',
                    'idempotency_key': 'ui-fail-003',
                    'engine': 'apimart',
                    'status': 'failed',
                    'error': 'image_safety',
                    'model': 'midjourney-niji-8',
                    'artifact_id': None,
                    'created_at': '2026-12-14T12:00:00+00:00',
                    'updated_at': '2026-12-14T12:00:10+00:00',
                    'request_params': {
                        'action': 'generate',
                        'prompt': 'failed test prompt',
                        'aspect_ratio': '1:1',
                        'speed': 'relax',
                    },
                },
            },
            'artifacts': {
                'art_out_hist001': {'media_type': 'image/png', 'bytes': full_png_bytes, 'chunks': 2},
                'art_src_base01': {'media_type': 'image/png', 'bytes': _png_bytes((90, 20, 40)), 'chunks': 1},
                'art_ref_extra02': {'media_type': 'image/png', 'bytes': _png_bytes((40, 90, 20)), 'chunks': 1},
                'art_oversized': {'media_type': 'image/png', 'bytes': oversized_png_bytes, 'chunks': 2},
            },
        }

        class MockImageMCPHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                return

            def _send_json(self, code: int, payload: dict):
                raw = json.dumps(payload, ensure_ascii=False).encode('utf-8')
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _check_auth(self) -> bool:
                state['requests'].append({
                    'method': self.command,
                    'path': self.path,
                    'headers': {k.lower(): v for k, v in self.headers.items()},
                })
                if self.headers.get('Authorization') != f'Bearer {imcp_token}':
                    self._send_json(401, {'code': 'UNAUTHORIZED', 'error': 'unauthorized'})
                    return False
                return True

            def do_GET(self):
                if not self._check_auth():
                    return
                if self.path.startswith('/api/tasks/'):
                    tid = self.path.split('/api/tasks/', 1)[1]
                    t = state['tasks'].get(tid)
                    if not t:
                        self._send_json(404, {'code': 'NOT_FOUND', 'error': 'not_found'})
                        return
                    self._send_json(200, t)
                    return
                m_thumb = re.fullmatch(r'/api/artifacts/([^/]+)/thumbnail/320', self.path)
                if m_thumb:
                    aid = m_thumb.group(1)
                    if aid not in state['artifacts']:
                        self._send_json(404, {'code': 'ARTIFACT_NOT_FOUND', 'error': 'artifact_not_found'})
                        return
                    self._send_json(200, {
                        'artifact_id': aid,
                        'edge': 320,
                        'media_type': 'image/webp',
                        'size': len(thumb_webp_bytes),
                        'data_b64': base64.b64encode(thumb_webp_bytes).decode('ascii'),
                    })
                    return
                m_chunk = re.fullmatch(r'/api/artifacts/([^/]+)/chunk/(\d+)', self.path)
                if m_chunk:
                    aid, c_idx = m_chunk.group(1), int(m_chunk.group(2))
                    art = state['artifacts'].get(aid)
                    if not art:
                        self._send_json(404, {'code': 'ARTIFACT_NOT_FOUND', 'error': 'artifact_not_found'})
                        return
                    data = art['bytes']
                    total_chunks = art.get('chunks', 1)
                    mid = max(1, len(data) // total_chunks)
                    slices = [data[:mid], data[mid:]] if total_chunks == 2 else [data]
                    if c_idx >= len(slices):
                        self._send_json(400, {'code': 'CHUNK_OUT_OF_RANGE', 'error': 'chunk_out_of_range'})
                        return
                    self._send_json(200, {
                        'artifact_id': aid,
                        'media_type': art['media_type'],
                        'size': len(data),
                        'chunk_index': c_idx,
                        'total_chunks': len(slices),
                        'data_b64': base64.b64encode(slices[c_idx]).decode('ascii'),
                    })
                    return
                self._send_json(404, {'error': 'not_found'})

            def do_POST(self):
                if not self._check_auth():
                    return
                length = int(self.headers.get('Content-Length') or '0')
                raw_body = self.rfile.read(length) if length > 0 else b''

                if self.path == '/api/tasks/query':
                    body = json.loads(raw_body.decode('utf-8') or '{}')
                    state['requests'][-1]['json'] = body
                    if body.get('engine') == 'apimart':
                        if state['apimart_empty']:
                            self._send_json(200, {'tasks': [], 'cleanup_candidates': [], 'total': 0, 'has_more': False})
                            return
                        q = (body.get('q') or '').lower()
                        all_tasks = list(state['tasks'].values())
                        if q:
                            all_tasks = [
                                t for t in all_tasks
                                if q in t['task_id'].lower()
                                or q in (t.get('request_params', {}).get('prompt', '').lower())
                            ]
                        cands = [
                            {'task_id': 'imgtask-review002', 'status': 'running', 'phase': 'submission_unknown'},
                            {'task_id': 'imgtask-fail003', 'status': 'failed', 'phase': None},
                        ]
                        self._send_json(200, {
                            'tasks': all_tasks,
                            'cleanup_candidates': cands if body.get('cleanup_summary') else [],
                            'total': len(all_tasks),
                            'limit': body.get('limit', 100),
                            'offset': body.get('offset', 0),
                            'has_more': False,
                        })
                        return
                    # Unfiltered query across all engines (most recent tasks first, including apimart when non-empty)
                    unfiltered = ([] if state['apimart_empty'] else list(state['tasks'].values())) + [
                        {'task_id': 'imgtask-other', 'project_id': 'proj-fallback-777', 'engine': 'codex'},
                    ]
                    self._send_json(200, {
                        'tasks': unfiltered[:int(body.get('limit', 10))],
                        'total': len(unfiltered),
                        'has_more': False,
                    })
                    return

                if self.path == '/api/tasks/cleanup':
                    body = json.loads(raw_body.decode('utf-8') or '{}')
                    state['cleanup_calls'].append(body)
                    self._send_json(200, {
                        'ok': True,
                        'recovered_count': 1 if body.get('clean_unknown') else 0,
                        'cleaned_unknown_count': 0,
                        'cleaned_failed_count': 1 if body.get('clean_failed') else 0,
                    })
                    return

                if self.path == '/api/artifacts/upload':
                    ctype = self.headers.get('Content-Type', '')
                    msg = BytesParser(policy=default_email_policy).parsebytes(
                        f'Content-Type: {ctype}\r\nMIME-Version: 1.0\r\n\r\n'.encode('utf-8') + raw_body
                    )
                    proj_id = 'default'
                    file_bytes = b''
                    file_name = ''
                    file_mime = 'image/png'
                    for part in msg.iter_parts():
                        disp_name = part.get_param('name', header='content-disposition')
                        if disp_name == 'project_id':
                            proj_id = part.get_content().strip()
                        elif disp_name == 'file':
                            file_name = part.get_filename() or 'upload.png'
                            file_mime = part.get_content_type()
                            payload_bytes = part.get_payload(decode=True)
                            file_bytes = payload_bytes if isinstance(payload_bytes, bytes) else b''
                    new_aid = f'art_upload_{len(state["uploads"]) + 1:03d}'
                    state['uploads'].append({
                        'artifact_id': new_aid,
                        'project_id': proj_id,
                        'filename': file_name,
                        'mime_type': file_mime,
                        'size': len(file_bytes),
                    })
                    state['artifacts'][new_aid] = {'media_type': file_mime, 'bytes': file_bytes, 'chunks': 1}
                    self._send_json(201, {
                        'status': 'completed',
                        'project_id': proj_id,
                        'artifact': {'artifact_id': new_aid, 'project_id': proj_id, 'media_type': file_mime},
                    })
                    return

                if self.path == '/api/tasks':
                    body = json.loads(raw_body.decode('utf-8') or '{}')
                    state['created_tasks'].append(body)
                    new_tid = f'imgtask-created-{len(state["created_tasks"]):03d}'
                    created_doc = {
                        'task_id': new_tid,
                        'project_id': body.get('project_id', 'default'),
                        'engine': body.get('engine'),
                        'model': body.get('model'),
                        'status': 'queued',
                        'request_params': body,
                    }
                    state['tasks'][new_tid] = created_doc
                    self._send_json(201, created_doc)
                    return

                self._send_json(404, {'error': 'not_found'})

        httpd = ThreadingHTTPServer(('127.0.0.1', 0), MockImageMCPHandler)
        port = httpd.server_address[1]
        server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        server_thread.start()

        # Poison HTTP_PROXY / HTTPS_PROXY to prove ImageMCPClient enforces trust_env=False (proxy bypass)
        old_http_proxy = os.environ.get('HTTP_PROXY')
        old_https_proxy = os.environ.get('HTTPS_PROXY')
        os.environ['HTTP_PROXY'] = 'http://127.0.0.1:1'
        os.environ['HTTPS_PROXY'] = 'http://127.0.0.1:1'
        ssot_service = None
        try:
            ssot_service = APIMart(
                Store(self.db_path, self.key),
                client=self.http,
                sleep_fn=lambda _: None,
                image_mcp_url=f'http://127.0.0.1:{port}/',
                image_mcp_token=f'  {imcp_token}  ',
            )
            ssot_mgmt = TestClient(create_app(ssot_service, self.mgmt_token))
            studio_headers = {
                **self.mgmt_headers,
                'X-Station-Id': 'station-5090-dev',
                'X-VF-Include-NSFW': '1',
            }

            # 1. Page 1/2 search (exclude_hidden=True) routes to Image MCP & recovers 100% full prompt + local billing
            w_resp = ssot_mgmt.post('/v1/calls/search', headers=studio_headers, json={
                'exclude_hidden': True,
                'limit': 100,
                'offset': 0,
            })
            self.assertEqual(w_resp.status_code, 200, w_resp.text)
            w_body = w_resp.json()
            self.assertEqual(w_body['total'], 3)
            self.assertEqual(w_body['default_project_id'], 'proj-drama-001')

            last_req = state['requests'][-1]
            self.assertEqual(last_req['path'], '/api/tasks/query')
            self.assertEqual(last_req['headers']['x-user-id'], self.user)
            self.assertEqual(last_req['headers']['x-organization-id'], self.org)
            self.assertEqual(last_req['headers']['x-station-id'], 'station-5090-dev')
            self.assertEqual(last_req['headers']['x-vf-include-nsfw'], '1')
            self.assertEqual(last_req['json']['engine'], 'apimart')
            self.assertTrue(last_req['json']['cleanup_summary'])

            by_id = {item['task_id']: item for item in w_body['items']}
            hist_item = by_id['imgtask-hist001']
            self.assertEqual(hist_item['call_id'], 'imgtask-hist001')
            self.assertEqual(hist_item['artifact_id'], 'art_out_hist001')
            self.assertEqual(hist_item['project_id'], 'proj-drama-001')
            self.assertIn('恢复自 Image MCP 的完整电影级长提示词', hist_item['prompt'])
            self.assertEqual(hist_item['action'], 'edit')
            self.assertEqual(hist_item['operation'], 'image.edit')
            self.assertEqual(hist_item['state'], 'completed')
            self.assertEqual(hist_item['cleanup_kind'], '')
            self.assertEqual(hist_item['settlement_amount'], '0.056')
            self.assertEqual(hist_item['estimated_cost'], '0.056')
            self.assertEqual(hist_item['settlement']['amount'], '0.056')
            self.assertEqual(hist_item['account_id'], acc_id)
            self.assertEqual(hist_item['account_name'], 'APIMart Gold')
            self.assertIsNone(hist_item['thumb_data_url'])
            self.assertEqual(hist_item['params']['sref'], 'https://cdn.example.com/ref.png')
            self.assertNotIn('secret999', json.dumps(hist_item))
            self.assertEqual(hist_item['params']['source_artifact_id'], 'art_src_base01')
            self.assertEqual(hist_item['params']['reference_artifact_ids'], ['art_ref_extra02'])

            self.assertEqual(by_id['imgtask-review002']['state'], 'running')
            self.assertEqual(by_id['imgtask-review002']['cleanup_kind'], 'review')
            self.assertEqual(by_id['imgtask-review002']['operation'], 'image.generate')
            self.assertTrue(by_id['imgtask-review002']['params']['thinking'])

            self.assertEqual(by_id['imgtask-fail003']['state'], 'failed')
            self.assertEqual(by_id['imgtask-fail003']['cleanup_kind'], 'failed')
            self.assertEqual(by_id['imgtask-fail003']['estimated_cost'], '0.041')

            # Default project inference fallback when user has 0 apimart tasks yet
            state['apimart_empty'] = True
            empty_resp = ssot_mgmt.post('/v1/calls/search', headers=studio_headers, json={'ssot_works': True})
            state['apimart_empty'] = False
            self.assertEqual(empty_resp.status_code, 200, empty_resp.text)
            self.assertEqual(empty_resp.json()['items'], [])
            self.assertEqual(empty_resp.json()['default_project_id'], 'proj-fallback-777')

            # 2. Page 3 (渠道管理 -> 调用结算日志, exclude_hidden absent/false) stays 100% on local SQLite!
            req_count_before_ledger = len(state['requests'])
            ledger_resp = ssot_mgmt.post('/v1/calls/search', headers=studio_headers, json={'limit': 50, 'offset': 0})
            self.assertEqual(ledger_resp.status_code, 200, ledger_resp.text)
            self.assertEqual(len(state['requests']), req_count_before_ledger)
            ledger_doc = ledger_resp.json()
            self.assertEqual(ledger_doc['total'], 2)
            self.assertEqual(ledger_doc['summary']['settlement']['amount'], '0.168')
            ledger_tids = {item['task_id'] for item in ledger_doc['items']}
            self.assertEqual(ledger_tids, {'imgtask-hist001', 'imgtask-ledger999'})

            # 3. POST /v1/calls/media: thumbnail (320px WebP), multi-chunk full image, input lookup, and >2.8MiB downscale
            m_thumb = ssot_mgmt.post('/v1/calls/media', headers=studio_headers, json={
                'call_id': 'imgtask-hist001',
                'artifact_id': 'art_out_hist001',
                'kind': 'output',
                'thumb': True,
            })
            self.assertEqual(m_thumb.status_code, 200, m_thumb.text)
            self.assertEqual(m_thumb.json()['artifact_id'], 'art_out_hist001')
            self.assertEqual(
                m_thumb.json()['data_url'],
                'data:image/webp;base64,' + base64.b64encode(thumb_webp_bytes).decode('ascii'),
            )

            m_full = ssot_mgmt.post('/v1/calls/media', headers=studio_headers, json={
                'call_id': 'imgtask-hist001',
                'kind': 'output',
                'thumb': False,
            })
            self.assertEqual(m_full.status_code, 200, m_full.text)
            self.assertEqual(m_full.json()['artifact_id'], 'art_out_hist001')
            self.assertEqual(
                m_full.json()['data_url'],
                'data:image/png;base64,' + base64.b64encode(full_png_bytes).decode('ascii'),
            )

            m_input_1 = ssot_mgmt.post('/v1/calls/media', headers=studio_headers, json={
                'task_id': 'imgtask-hist001',
                'kind': 'input',
                'index': 1,
                'thumb': True,
            })
            self.assertEqual(m_input_1.status_code, 200, m_input_1.text)
            self.assertEqual(m_input_1.json()['artifact_id'], 'art_ref_extra02')

            m_oversized = ssot_mgmt.post('/v1/calls/media', headers=studio_headers, json={
                'artifact_id': 'art_oversized',
                'thumb': False,
            })
            self.assertEqual(m_oversized.status_code, 200, m_oversized.text)
            self.assertLess(len(m_oversized.content), 3_900_000)
            self.assertEqual(m_oversized.json()['mime_type'], 'image/webp')
            decoded_over = base64.b64decode(m_oversized.json()['data_url'].split(',', 1)[1])
            self.assertLessEqual(len(decoded_over), 2_800_000)

            # 4. POST /v1/calls/cleanup forwards engine="apimart" + clean_unknown + clean_failed + task_ids
            c_resp = ssot_mgmt.post('/v1/calls/cleanup', headers=studio_headers, json={
                'items': [
                    {'call_id': 'imgtask-review002', 'kind': 'review'},
                    {'task_id': 'imgtask-fail003', 'kind': 'failed'},
                    {'task_id': 'imgtask-keep004', 'kind': 'review'},
                ],
            })
            self.assertEqual(c_resp.status_code, 200, c_resp.text)
            self.assertEqual(c_resp.json(), {'schema_version': 1, 'recovered': 1, 'removed': 1, 'kept': 1})
            self.assertEqual(state['cleanup_calls'][-1], {
                'engine': 'apimart',
                'clean_unknown': True,
                'clean_failed': True,
                'task_ids': ['imgtask-review002', 'imgtask-fail003', 'imgtask-keep004'],
            })

            # 5. POST /v1/calls/inputs multipart upload & POST /v1/calls/submit -> Image MCP POST /api/tasks
            ref_url = 'data:image/png;base64,' + base64.b64encode(_png_bytes((11, 22, 33))).decode('ascii')
            up_resp = ssot_mgmt.post('/v1/calls/inputs', headers=studio_headers, json={
                'data_url': ref_url,
                'filename': 'hero_base.png',
            })
            self.assertEqual(up_resp.status_code, 200, up_resp.text)
            up_body = up_resp.json()
            self.assertEqual(up_body['artifact_id'], 'art_upload_001')
            self.assertEqual(up_body['input_id'], 'art_upload_001')
            # Inferred from user's first Image MCP task since project_id was omitted
            self.assertEqual(up_body['project_id'], 'proj-drama-001')
            self.assertEqual(up_body['mime'], 'image/png')
            self.assertTrue(up_body['thumb_data_url'].startswith('data:image/webp;base64,'))
            self.assertEqual(state['uploads'][-1]['filename'], 'hero_base.png')

            # Submit edit task combining existing artwork artifact_id (no re-upload!) + uploaded input
            sub_edit = ssot_mgmt.post('/v1/calls/submit', headers=studio_headers, json={
                'operation_id': 'ui-ssot-edit-001',
                'project_id': 'proj-custom-888',
                'account_id': acc_id,
                'model_id': 'midjourney-v8.2',
                'action': 'edit',
                'prompt': '将 @底图 转为冷调电影夜景并参考 @图片2 光影',
                'params': {
                    'aspect_ratio': '16:9',
                    'speed': 'turbo',
                    'raw': True,
                    'hd': True,
                    'stylize': 220,
                    'sref': '998877',
                    'sw': 150,
                },
                'inputs': [
                    {'artifact_id': 'art_out_hist001'},
                    {'input_id': up_body['input_id']},
                ],
            })
            self.assertEqual(sub_edit.status_code, 201, sub_edit.text)
            self.assertEqual(sub_edit.json()['call_id'], 'imgtask-created-001')
            self.assertEqual(sub_edit.json()['task_id'], 'imgtask-created-001')
            self.assertEqual(sub_edit.json()['state'], 'queued')

            sent_task = state['created_tasks'][-1]
            self.assertEqual(sent_task['engine'], 'apimart')
            self.assertEqual(sent_task['project_id'], 'proj-custom-888')
            self.assertEqual(sent_task['idempotency_key'], 'ui-ssot-edit-001')
            self.assertEqual(sent_task['model'], 'midjourney-v8.2')
            self.assertEqual(sent_task['action'], 'edit')
            self.assertEqual(sent_task['source_artifact_id'], 'art_out_hist001')
            self.assertEqual(sent_task['reference_artifact_ids'], ['art_upload_001'])
            self.assertEqual(sent_task['channel_account_id'], acc_id)
            self.assertEqual(sent_task['speed'], 'turbo')
            self.assertEqual(sent_task['stylize'], 220)

            # Submit generate task with reference images -> reference_artifact_ids only
            sub_gen = ssot_mgmt.post('/v1/calls/submit', headers=studio_headers, json={
                'operation_id': 'ui-ssot-gen-002',
                'model_id': 'midjourney-v9',
                'action': 'generate',
                'prompt': 'epic mountain fortress --thinking',
                'params': {'aspect_ratio': '16:9', 'speed': 'fast', 'thinking': True},
                'artifact_ids': ['art_upload_001'],
            })
            self.assertEqual(sub_gen.status_code, 201, sub_gen.text)
            sent_gen = state['created_tasks'][-1]
            self.assertEqual(sent_gen['action'], 'generate')
            self.assertNotIn('source_artifact_id', sent_gen)
            self.assertEqual(sent_gen['reference_artifact_ids'], ['art_upload_001'])
            self.assertEqual(sent_gen['project_id'], 'proj-drama-001')

            # Error responses >= 400 always carry top-level UPPER_SNAKE_CASE "code"
            bad_sub = ssot_mgmt.post('/v1/calls/submit', headers=studio_headers, json={
                'operation_id': 'ui-ssot-bad-v9-edit',
                'model_id': 'midjourney-v9',
                'action': 'edit',
                'prompt': 'invalid v9 edit',
                'inputs': [{'artifact_id': 'art_out_hist001'}],
            })
            self.assertEqual(bad_sub.status_code, 400)
            self.assertEqual(bad_sub.json()['code'], 'CAPABILITY_NOT_SUPPORTED')
        finally:
            if ssot_service is not None:
                ssot_service.image_mcp.close()
            httpd.shutdown()
            httpd.server_close()
            if old_http_proxy is None:
                os.environ.pop('HTTP_PROXY', None)
            else:
                os.environ['HTTP_PROXY'] = old_http_proxy
            if old_https_proxy is None:
                os.environ.pop('HTTPS_PROXY', None)
            else:
                os.environ['HTTPS_PROXY'] = old_https_proxy

    def test_submit_fail_closed_without_image_mcp(self):
        fc_service = APIMart(Store(self.db_path, self.key), client=self.http, sleep_fn=lambda _: None)
        fc_mgmt = TestClient(create_app(fc_service, self.mgmt_token))
        acc_resp = fc_mgmt.post('/v1/accounts/search', headers=self.mgmt_headers, json={'offset': 0, 'limit': 10})
        self.assertEqual(acc_resp.status_code, 200)
        self.assertIs(acc_resp.json().get('image_mcp_ssot'), False)

        sub_resp = fc_mgmt.post('/v1/calls/submit', headers=self.mgmt_headers, json={
            'operation_id': 'ui-fail-closed-001',
            'model_id': 'midjourney-v9',
            'action': 'generate',
            'prompt': 'must not bypass image mcp',
        })
        self.assertEqual(sub_resp.status_code, 503)
        self.assertEqual(sub_resp.json().get('code'), 'IMAGE_MCP_REQUIRED')
        listed = fc_mgmt.post('/v1/calls/search', headers=self.mgmt_headers, json={'limit': 20, 'offset': 0})
        self.assertEqual(listed.json().get('total'), 0)


if __name__ == '__main__':
    unittest.main()
