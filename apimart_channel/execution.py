"""Account-bound APIMart Midjourney v8.2 / Niji 8 async execution."""
from __future__ import annotations

import base64
from contextlib import nullcontext
from decimal import Decimal
import io
import json
import math
import os
import re
import time
from urllib.parse import urlsplit

import httpx
from PIL import Image

from .image import image, MAX_BYTES
from .profile import origin
from .proxy import ProxyUnavailable
from .store import Conflict, now

MODEL = 'midjourney-v8.2'
DEFAULT_MODELS = 'midjourney-v8.2,midjourney-niji-8'
MODELS = {'midjourney-v8.2', 'midjourney-niji-8'}
ASPECT_RATIOS = {'1:1', '16:9', '9:16', '4:3', '3:4', '3:2', '2:3'}
SPEEDS = {'fast', 'relax', 'turbo'}
ESTIMATED_COST_USD = {
    'relax': Decimal('0.041'),
    'fast': Decimal('0.056'),
    'turbo': Decimal('0.112'),
}
_INLINE_AR = re.compile(r'(?:^|\s)--ar\s+\S+', re.IGNORECASE)
_INLINE_VERSION = re.compile(r'(?:^|\s)(?:--v|--version|--niji)(?:\s+\S+)?', re.IGNORECASE)


def _aspect_ratio_from_size(size: str) -> str | None:
    try:
        width, height = map(int, size.lower().split('x'))
    except (ValueError, AttributeError):
        return None
    if width <= 0 or height <= 0:
        return None
    divisor = math.gcd(width, height)
    ratio = f'{width // divisor}:{height // divisor}'
    return ratio if ratio in ASPECT_RATIOS else None


def payload(value):
    allowed_keys = {'prompt', 'action', 'aspect_ratio', 'size', 'speed', 'quality', 'images'}
    if not isinstance(value, dict) or set(value) - allowed_keys:
        raise ValueError('invalid_payload')
    prompt = value.get('prompt')
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 16000:
        raise ValueError('invalid_prompt')
    action = value.get('action', 'generate')
    if action not in {'generate', 'edit'}:
        raise ValueError('unsupported_parameter')
    aspect_ratio = value.get('aspect_ratio')
    size = value.get('size')
    if aspect_ratio is None and isinstance(size, str) and size.strip():
        aspect_ratio = _aspect_ratio_from_size(size.strip())
    if aspect_ratio is None:
        aspect_ratio = '1:1'
    if not isinstance(aspect_ratio, str) or aspect_ratio not in ASPECT_RATIOS:
        raise ValueError('unsupported_parameter')
    speed = value.get('speed', 'fast')
    if not isinstance(speed, str) or speed.lower() not in SPEEDS:
        raise ValueError('unsupported_parameter')
    speed = speed.lower()
    images = value.get('images', [])
    if not isinstance(images, list) or len(images) > 4:
        raise ValueError('invalid_references')
    if action == 'edit' and not images:
        raise ValueError('invalid_references')

    def checked(item):
        result = image(item, source=True)
        return {key: result[key] for key in ('mime_type', 'data')}

    return {
        'prompt': prompt.strip(),
        'action': action,
        'aspect_ratio': aspect_ratio,
        'speed': speed,
        'images': [checked(item) for item in images],
    }


class UpstreamGenerationFailed(Exception):
    def __init__(self, reason_code: str, provider_id: str | None = None, detail: str | None = None):
        super().__init__(reason_code)
        self.reason_code = reason_code
        self.provider_id = provider_id
        self.detail = detail


def _unwrap_data(body: dict) -> dict:
    if not isinstance(body, dict):
        return {}
    raw = body.get('data')
    if isinstance(raw, list) and raw and isinstance(raw[0], dict):
        return raw[0]
    if isinstance(raw, dict):
        return raw
    return {}


def _extract_task_id(body: dict) -> str | None:
    if not isinstance(body, dict):
        return None
    data = _unwrap_data(body)
    for candidate in (data.get('task_id'), data.get('id'), body.get('task_id'), body.get('id')):
        if isinstance(candidate, str) and candidate.strip() and len(candidate.strip()) <= 256:
            return candidate.strip()
    return None


def _extract_status(body: dict) -> str:
    if not isinstance(body, dict):
        return ''
    data = _unwrap_data(body)
    raw = data.get('status') or body.get('status') or ''
    return str(raw).strip().lower()


def _extract_error_detail(body: dict) -> str | None:
    if not isinstance(body, dict):
        return None
    data = _unwrap_data(body)
    for candidate in (data.get('error'), data.get('fail_reason'), data.get('message'), body.get('error'), body.get('message')):
        if isinstance(candidate, dict):
            msg = str(candidate.get('message') or candidate.get('reason') or candidate.get('code') or '').strip()
            if msg:
                return msg[:2000]
        elif isinstance(candidate, str) and candidate.strip():
            return candidate.strip()[:2000]
    return None


def _extract_image_urls(body: dict) -> list[str]:
    if not isinstance(body, dict):
        return []
    data = _unwrap_data(body)
    result = data.get('result') if isinstance(data.get('result'), dict) else {}
    top_result = body.get('result') if isinstance(body.get('result'), dict) else {}
    candidates = []
    for container in (
        result.get('images'),
        data.get('image_urls'),
        data.get('images'),
        top_result.get('images'),
        body.get('image_urls'),
        body.get('images'),
    ):
        if isinstance(container, list):
            for item in container:
                if isinstance(item, str) and item.strip():
                    candidates.append(item.strip())
                elif isinstance(item, dict):
                    url = item.get('url') or item.get('image_url')
                    if isinstance(url, str) and url.strip():
                        candidates.append(url.strip())
                    elif isinstance(url, list):
                        for u in url:
                            if isinstance(u, str) and u.strip():
                                candidates.append(u.strip())
    for single in (result.get('image_url'), data.get('image_url'), body.get('image_url')):
        if isinstance(single, str) and single.strip():
            candidates.append(single.strip())
    urls: list[str] = []
    for url in candidates:
        parsed = urlsplit(url)
        if parsed.scheme == 'https' and parsed.hostname and url not in urls:
            urls.append(url)
    return urls


def _decode_image_bytes(raw: bytes) -> dict:
    if not raw or len(raw) > MAX_BYTES:
        raise ValueError('invalid_image_response')
    with Image.open(io.BytesIO(raw)) as output:
        mime = Image.MIME.get(output.format)
    if not mime:
        raise ValueError('invalid_image_response')
    encoded = base64.b64encode(raw).decode('ascii')
    return image({'mime_type': mime, 'data': encoded})


class Execution:
    def __init__(self, calls, client, *, transport=None, sleep_fn=None):
        self.calls, self.client, self.transport = calls, client, transport
        self.sleep_fn = sleep_fn or time.sleep
        self.models = {m.strip() for m in os.environ.get('APIMART_IMAGE_MODELS', DEFAULT_MODELS).split(',') if m.strip()}
        if not self.models or not self.models <= MODELS:
            raise ValueError('invalid_image_models')
        self.poll_interval = float(os.environ.get('APIMART_POLL_INTERVAL_SECONDS', '2.0'))
        self.poll_timeout = float(os.environ.get('APIMART_POLL_TIMEOUT_SECONDS', '300.0'))
        with calls.store.connect() as db:
            db.execute('CREATE TABLE IF NOT EXISTS channel_results ('
                       'call_id TEXT PRIMARY KEY, ciphertext BLOB NOT NULL, created_at TEXT NOT NULL)')

    def request(self, value, model):
        prompt = value['prompt']
        body: dict = {'prompt': prompt, 'speed': value['speed']}
        if not _INLINE_AR.search(prompt):
            body['size'] = value['aspect_ratio']
        if model == 'midjourney-v8.2':
            if not _INLINE_VERSION.search(prompt):
                body['version'] = '8.2'
        elif model == 'midjourney-niji-8':
            if not _INLINE_VERSION.search(prompt):
                body['prompt'] = f'{prompt} --niji 8'
        if value['images']:
            body['image_urls'] = [
                f"data:{item['mime_type']};base64,{item['data']}"
                for item in value['images']
            ]
        return '/midjourney/generations/imagine', {'json': body}

    def _poll_and_fetch(self, client, base: str, headers: dict, task_id: str) -> dict:
        deadline = time.monotonic() + max(self.poll_timeout, 1.0)
        while True:
            resp = client.get(f'{base}/tasks/{task_id}', headers=headers, timeout=30, follow_redirects=False)
            if resp.status_code in {401, 403}:
                raise UpstreamGenerationFailed('unauthorized', provider_id=task_id)
            if not resp.is_success:
                if time.monotonic() >= deadline:
                    raise httpx.TimeoutException('poll_timeout')
                self.sleep_fn(self.poll_interval)
                continue
            data = resp.json()
            status = _extract_status(data)
            if status in {'completed', 'succeeded', 'success'}:
                urls = _extract_image_urls(data)
                if not urls:
                    raise UpstreamGenerationFailed('no_image_returned', provider_id=task_id)
                img_resp = client.get(urls[0], timeout=60, follow_redirects=True)
                if not img_resp.is_success:
                    raise ValueError('image_download_failed')
                return _decode_image_bytes(img_resp.content)
            if status in {'failed', 'error', 'cancelled', 'canceled'}:
                detail = _extract_error_detail(data)
                lower = (detail or '').lower()
                reason = 'image_safety' if any(k in lower for k in ('safety', 'policy', 'banned', 'nsfw', 'moderation')) else 'upstream_failed'
                raise UpstreamGenerationFailed(reason, provider_id=task_id, detail=detail)
            if time.monotonic() >= deadline:
                raise httpx.TimeoutException('poll_timeout')
            self.sleep_fn(self.poll_interval)

    def submit(self, organization, caller, operation, task, model, value, account, ceiling):
        model = model or MODEL
        if model not in self.models:
            raise ValueError('capability_not_supported')
        value = payload(value)
        estimated = ESTIMATED_COST_USD.get(value['speed'], ESTIMATED_COST_USD['fast'])
        if ceiling is not None:
            try:
                parsed_ceiling = Decimal(str(ceiling))
            except (ValueError, TypeError, ArithmeticError):
                raise ValueError('invalid_amount') from None
            if parsed_ceiling < estimated:
                raise Conflict('quota_exhausted')
        row, fresh = self.calls.reserve(organization, caller, operation, task, model, value, account, ceiling, action=value['action'])
        if not fresh:
            return self.calls.project(row)
        try:
            base, key = origin(row['api_url']), self.calls.credential(row)
            endpoint, arguments = self.request(value, model)
        except (ValueError, Conflict):
            self.calls.diagnosed(row['id'], 'prepare', 'request_preparation_failed')
            self.calls.rejected(row['id'])
            raise
        headers = {'Authorization': 'Bearer ' + key, 'Accept': 'application/json'}
        stage, status, request_id = 'transport', None, None
        try:
            if self.transport is None and json.loads(row['proxy_json']) != {'mode': 'direct'}:
                raise ProxyUnavailable()
            with self.transport(organization, json.loads(row['proxy_json'])) if self.transport else nullcontext(self.client) as client:
                resp = client.post(base + endpoint, headers=headers, timeout=60, follow_redirects=False, **arguments)
                stage, status = 'response', resp.status_code
                request_id = resp.headers.get('x-request-id')
                if request_id and key in request_id:
                    request_id = None
                if resp.status_code in {400, 401, 403, 422}:
                    self.calls.diagnosed(row['id'], stage, 'upstream_http_error', status, request_id)
                    self.calls.rejected(row['id'])
                elif resp.is_success:
                    stage = 'decode'
                    body = resp.json()
                    task_id = _extract_task_id(body)
                    if not task_id:
                        self.calls.diagnosed(row['id'], stage, 'missing_task_id', status, request_id)
                    else:
                        stage = 'poll'
                        output = self._poll_and_fetch(client, base, headers, task_id)
                        self.finish(row['id'], output, provider_id=task_id)
                else:
                    self.calls.diagnosed(row['id'], stage, 'upstream_http_error', status, request_id)
        except ProxyUnavailable:
            self.calls.diagnosed(row['id'], 'prepare', 'proxy_unavailable')
            self.calls.rejected(row['id'])
            raise Conflict('proxy_unavailable') from None
        except UpstreamGenerationFailed as exc:
            self.finish(row['id'], None, reason_code=exc.reason_code, provider_id=exc.provider_id, error_detail=exc.detail)
        except httpx.TimeoutException:
            self.calls.diagnosed(row['id'], stage, 'upstream_timeout', status, request_id)
        except httpx.HTTPError:
            self.calls.diagnosed(row['id'], stage, 'upstream_transport_error', status, request_id)
        except (ValueError, TypeError, KeyError, AttributeError, OSError, Image.DecompressionBombError):
            self.calls.diagnosed(row['id'], stage, 'invalid_image_response', status, request_id)
        return self.calls.project(self.calls.get(organization, row['id'], caller))

    def finish(self, call_id, output, *, reason_code=None, provider_id=None, error_detail=None):
        timestamp = now()
        error_json = json.dumps({'code': reason_code, 'message': error_detail}, ensure_ascii=False) if error_detail else None
        with self.calls.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT state FROM channel_calls WHERE id=?', (call_id,)).fetchone()
            if row is None or row['state'] != 'acceptance_unknown':
                return
            if output is not None:
                encrypted = self.calls.store.cipher.encrypt(json.dumps(output).encode())
                db.execute('INSERT INTO channel_results VALUES (?,?,?)', (call_id, encrypted, timestamp))
                db.execute("UPDATE channel_calls SET state='completed',accepted=1,provider_request_id=COALESCE(?,provider_request_id),"
                           "updated_at=?,finished_at=?,revision=revision+1 WHERE id=?",
                           (provider_id, timestamp, timestamp, call_id))
            else:
                db.execute("UPDATE channel_calls SET state='failed',accepted=1,provider_request_id=COALESCE(?,provider_request_id),"
                           "reason_code=?,error_json=?,updated_at=?,finished_at=?,revision=revision+1 WHERE id=?",
                           (provider_id, reason_code, error_json, timestamp, timestamp, call_id))

    def result(self, organization, caller, call_id):
        row = self.calls.get(organization, call_id, caller)
        with self.calls.store.connect() as db:
            result = db.execute('SELECT ciphertext FROM channel_results WHERE call_id=?', (call_id,)).fetchone()
        if result is None:
            raise Conflict('result_not_available')
        return {**self.calls.project(row), 'image': json.loads(self.calls.store.cipher.decrypt(result['ciphertext']))}
