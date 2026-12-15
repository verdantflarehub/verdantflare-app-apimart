"""Account-bound APIMart Midjourney v9 / v8.2 / Niji 8 async execution."""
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

from .image import encode_bounded_media, image, make_webp_thumb, parse_data_url, MAX_BYTES
from .profile import origin
from .proxy import ProxyUnavailable
from .store import Conflict, now

MODEL = 'midjourney-v8.2'
DEFAULT_MODELS = 'midjourney-v9,midjourney-v8.2,midjourney-niji-8'
MODELS = {'midjourney-v9', 'midjourney-v8.2', 'midjourney-niji-8'}
ASPECT_RATIOS = {'1:1', '16:9', '9:16', '4:3', '3:4', '3:2', '2:3'}
SPEEDS = {'fast', 'relax', 'turbo'}
ESTIMATED_COST_USD = {
    'relax': Decimal('0.041'),
    'fast': Decimal('0.056'),
    'turbo': Decimal('0.112'),
}
_INLINE_AR = re.compile(r'(?:^|\s)--ar\s+\S+', re.IGNORECASE)
_INLINE_VERSION = re.compile(r'(?:^|\s)(?:--v|--version|--niji)(?:\s+\S+)?', re.IGNORECASE)
_INLINE_CW = re.compile(r'(?:^|\s)--cw\s+\S+', re.IGNORECASE)
_INLINE_DRAFT = re.compile(r'(?:^|\s)--draft(?:\s|$)', re.IGNORECASE)
_INLINE_STYLE_RAW = re.compile(r'(?:^|\s)--style\s+raw(?:\s|$)', re.IGNORECASE)
_INLINE_THINKING = re.compile(r'(?:^|\s)--thinking(?:\s|$)', re.IGNORECASE)
_SREF_TOKEN = re.compile(r'^(?:\d+|random)$', re.IGNORECASE)


def _optional_https_url(value, field_name: str) -> str | None:
    if value is None or value == '':
        return None
    if not isinstance(value, str) or len(value.strip()) > 2048:
        raise ValueError(f'invalid_{field_name}')
    text = value.strip()
    parsed = urlsplit(text)
    if parsed.scheme != 'https' or not parsed.hostname:
        raise ValueError(f'invalid_{field_name}')
    return text


def _optional_sref(value) -> str | list[str] | None:
    if value is None or value == '':
        return None
    if isinstance(value, list):
        items = [_validate_sref_item(item) for item in value]
        if not items or len(items) > 16:
            raise ValueError('invalid_sref')
        return items
    if not isinstance(value, str) or len(value.strip()) > 4096:
        raise ValueError('invalid_sref')
    tokens = value.strip().split()
    if not tokens or len(tokens) > 16:
        raise ValueError('invalid_sref')
    validated = [_validate_sref_item(tok) for tok in tokens]
    return ' '.join(validated)


def _validate_sref_item(item) -> str:
    if not isinstance(item, str) or not item.strip() or len(item.strip()) > 2048:
        raise ValueError('invalid_sref')
    text = item.strip()
    if _SREF_TOKEN.match(text):
        return text
    parsed = urlsplit(text)
    if parsed.scheme == 'https' and parsed.hostname:
        return text
    raise ValueError('invalid_sref')


def _optional_bool(value) -> bool | None:
    if value is None or value == '':
        return None
    if isinstance(value, bool):
        return value
    raise ValueError('unsupported_parameter')


def _optional_text(value, max_len: int) -> str | None:
    if value is None or value == '':
        return None
    if not isinstance(value, str):
        raise ValueError('unsupported_parameter')
    text = value.strip()
    if not text:
        return None
    if len(text) > max_len:
        raise ValueError('unsupported_parameter')
    return text


def _optional_int(value, low: int, high: int) -> int | None:
    if value is None or value == '':
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < low or value > high:
        raise ValueError('unsupported_parameter')
    return value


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
    allowed_keys = {
        'prompt', 'action', 'aspect_ratio', 'size', 'speed', 'quality', 'images',
        'stylize', 'chaos', 'weird', 'seed', 'negative_prompt',
        'sref', 'sw', 'cref', 'cw', 'personalize', 'hd', 'raw', 'thinking',
        'upscale', 'upscale_index',
    }
    if not isinstance(value, dict) or set(value) - allowed_keys:
        raise ValueError('invalid_payload')
    prompt = value.get('prompt')
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 16000:
        raise ValueError('invalid_prompt')
    action = value.get('action', 'generate')
    if action not in {'generate', 'edit'}:
        raise ValueError('unsupported_parameter')
    if action == 'edit' and _INLINE_DRAFT.search(prompt):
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
    stylize = _optional_int(value.get('stylize'), 0, 1000)
    chaos = _optional_int(value.get('chaos'), 0, 100)
    weird = _optional_int(value.get('weird'), 0, 3000)
    seed = _optional_int(value.get('seed'), 0, 4294967295)
    negative_prompt = _optional_text(value.get('negative_prompt'), 2000)
    sref = _optional_sref(value.get('sref'))
    sw = _optional_int(value.get('sw'), 0, 1000)
    cref = _optional_https_url(value.get('cref'), 'cref')
    cw = _optional_int(value.get('cw'), 0, 100)
    personalize = _optional_text(value.get('personalize'), 512)
    hd = _optional_bool(value.get('hd'))
    raw = _optional_bool(value.get('raw'))
    thinking = _optional_bool(value.get('thinking'))
    raw_upscale = value.get('upscale', False)
    if isinstance(raw_upscale, bool):
        upscale = raw_upscale
    elif isinstance(raw_upscale, str) and raw_upscale.strip().lower() in {'2k', '4k', 'true', '1', 'yes'}:
        upscale = True
    elif raw_upscale in (None, '', 'false', '0', 'no'):
        upscale = False
    else:
        raise ValueError('unsupported_parameter')
    upscale_index = _optional_int(value.get('upscale_index'), 1, 4) or 1
    images = value.get('images', [])
    if not isinstance(images, list) or len(images) > 4:
        raise ValueError('invalid_references')
    if action == 'edit' and not images:
        raise ValueError('invalid_references')

    def checked(item):
        result = image(item, source=True)
        return {key: result[key] for key in ('mime_type', 'data')}

    normalized = {
        'prompt': prompt.strip(),
        'action': action,
        'aspect_ratio': aspect_ratio,
        'speed': speed,
        'images': [checked(item) for item in images],
        'upscale': upscale,
        'upscale_index': upscale_index,
    }
    for key, val in (
        ('stylize', stylize), ('chaos', chaos), ('weird', weird), ('seed', seed),
        ('negative_prompt', negative_prompt), ('sref', sref), ('sw', sw),
        ('cref', cref), ('cw', cw), ('personalize', personalize),
        ('hd', hd), ('raw', raw), ('thinking', thinking),
    ):
        if val is not None:
            normalized[key] = val
    return normalized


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
        is_edit = value['action'] == 'edit'
        if is_edit and model == 'midjourney-v9':
            raise ValueError('capability_not_supported')
        if model in ('midjourney-v9', 'midjourney-v8.2') and _INLINE_STYLE_RAW.search(prompt):
            raise ValueError('unsupported_parameter')
        if model != 'midjourney-v9' and (value.get('thinking') is True or _INLINE_THINKING.search(prompt)):
            raise ValueError('unsupported_parameter')
        if model == 'midjourney-niji-8' and (value.get('cref') is not None or value.get('cw') is not None):
            raise ValueError('unsupported_parameter')
        if value.get('cw') is not None and not _INLINE_CW.search(prompt):
            prompt = f"{prompt} --cw {value['cw']}"
        if value.get('thinking') is True and not _INLINE_THINKING.search(prompt):
            prompt = f'{prompt} --thinking'
        body: dict = {'prompt': prompt, 'speed': value['speed']}
        if not _INLINE_AR.search(prompt):
            body['size'] = value['aspect_ratio']
        if model == 'midjourney-v9':
            if not _INLINE_VERSION.search(prompt):
                body['version'] = '9'
        elif model == 'midjourney-v8.2':
            if not _INLINE_VERSION.search(prompt):
                body['version'] = '8.2'
        elif model == 'midjourney-niji-8':
            if not _INLINE_VERSION.search(prompt):
                if is_edit:
                    body['version'] = 'niji 8'
                else:
                    body['prompt'] = f'{prompt} --niji 8'
        for key in ('stylize', 'chaos', 'weird', 'seed', 'negative_prompt', 'sref', 'sw', 'cref', 'personalize'):
            if value.get(key) is not None:
                body[key] = value[key]
        for flag in ('hd', 'raw'):
            if value.get(flag) is True:
                body[flag] = True
        if value['images']:
            body['image_urls'] = [
                f"data:{item['mime_type']};base64,{item['data']}"
                for item in value['images']
            ]
        endpoint = '/midjourney/generations/edits' if is_edit else '/midjourney/generations/imagine'
        return endpoint, {'json': body}

    def _try_upscale(self, client, base: str, headers: dict, parent_task_id: str, index: int, speed: str) -> tuple[dict | None, str | None]:
        try:
            up_resp = client.post(
                f'{base}/midjourney/generations/upscale',
                headers=headers,
                json={'task_id': parent_task_id, 'index': index, 'speed': speed},
                timeout=60,
                follow_redirects=False,
            )
            if not up_resp.is_success:
                return None, None
            up_task_id = _extract_task_id(up_resp.json())
            if not up_task_id:
                return None, None
            return self._poll_and_fetch(client, base, headers, up_task_id), up_task_id
        except Exception:
            return None, None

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

    def resolve_source_call_image(self, organization: str, identifier: str) -> dict:
        row = self.calls.find_call(organization, identifier)
        with self.calls.store.connect() as db:
            res = db.execute('SELECT ciphertext FROM channel_results WHERE call_id=?', (row['id'],)).fetchone()
        if res is None:
            raise KeyError('result_not_available')
        obj = json.loads(self.calls.store.cipher.decrypt(res['ciphertext']))
        raw = base64.b64decode(obj['data'])
        if len(raw) > 10 * 1024 * 1024:
            bounded = encode_bounded_media(obj, max_data_url_bytes=2_700_000)
            parsed = parse_data_url(bounded['data_url'], source=True)
            return {'mime_type': parsed['mime_type'], 'data': parsed['data']}
        checked = image({'mime_type': obj['mime_type'], 'data': obj['data']}, source=True)
        return {'mime_type': checked['mime_type'], 'data': checked['data']}

    def media(self, organization: str, identifier: str, *, kind: str = 'output', idx: int = 0) -> dict:
        if kind not in {'output', 'input'} or type(idx) is not int or not 0 <= idx < 4:
            raise ValueError('invalid_request')
        row = self.calls.find_call(organization, identifier)
        if kind == 'input':
            thumbs = json.loads(row.get('input_thumbs_json') or '[]')
            if not isinstance(thumbs, list) or idx >= len(thumbs):
                raise KeyError('input_not_found')
            parsed = parse_data_url(thumbs[idx], source=False)
            return {
                'schema_version': 1,
                'call_id': row['id'],
                'mime_type': parsed['mime_type'],
                'width': parsed['width'],
                'height': parsed['height'],
                'data_url': thumbs[idx],
            }
        with self.calls.store.connect() as db:
            res = db.execute('SELECT ciphertext FROM channel_results WHERE call_id=?', (row['id'],)).fetchone()
        if res is None:
            raise KeyError('result_not_available')
        obj = json.loads(self.calls.store.cipher.decrypt(res['ciphertext']))
        bounded = encode_bounded_media(obj)
        return {'schema_version': 1, 'call_id': row['id'], **bounded}

    def prepare(self, organization, caller, operation, task, model, value, account, ceiling, *,
                source='mcp', initial_state='acceptance_unknown'):
        is_edit_payload = isinstance(value, dict) and value.get('action') == 'edit'
        model = model or ('midjourney-v8.2' if is_edit_payload else MODEL)
        if model not in self.models or (is_edit_payload and model == 'midjourney-v9'):
            raise ValueError('capability_not_supported')
        value = payload(value)
        if source == 'studio_ui':
            self.request(value, model)
        estimated = ESTIMATED_COST_USD.get(value['speed'], ESTIMATED_COST_USD['fast'])
        if ceiling is not None:
            try:
                parsed_ceiling = Decimal(str(ceiling))
            except (ValueError, TypeError, ArithmeticError):
                raise ValueError('invalid_amount') from None
            if parsed_ceiling < estimated:
                raise Conflict('quota_exhausted')
        row, fresh = self.calls.reserve(
            organization, caller, operation, task, model, value, account, ceiling,
            action=value['action'], source=source, initial_state=initial_state,
        )
        return row, fresh, value, model

    def execute_reserved(self, organization, row, value, model, *, async_mode=False):
        try:
            base, key = origin(row['api_url']), self.calls.credential(row)
            endpoint, arguments = self.request(value, model)
        except (ValueError, Conflict):
            self.calls.diagnosed(row['id'], 'prepare', 'request_preparation_failed')
            self.calls.rejected(row['id'], reason='request_preparation_failed' if async_mode else None)
            if not async_mode:
                raise
            return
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
                    self.calls.rejected(row['id'], reason='upstream_http_error' if async_mode else None)
                elif resp.is_success:
                    stage = 'decode'
                    body = resp.json()
                    task_id = _extract_task_id(body)
                    if not task_id:
                        self.calls.diagnosed(row['id'], stage, 'missing_task_id', status, request_id)
                        if async_mode:
                            self.finish(row['id'], None, reason_code='missing_task_id', error_detail='上游未返回任务号')
                    else:
                        if async_mode:
                            self.calls.accepted(row['id'], task_id)
                            self.calls.observed(row['id'], 'in_progress')
                        stage = 'poll'
                        output = self._poll_and_fetch(client, base, headers, task_id)
                        final_provider_id = task_id
                        if value.get('upscale'):
                            up_output, up_task_id = self._try_upscale(
                                client, base, headers, task_id,
                                int(value.get('upscale_index', 1)), value['speed'],
                            )
                            if up_output is not None:
                                output = up_output
                                final_provider_id = up_task_id or task_id
                        self.finish(row['id'], output, provider_id=final_provider_id)
                else:
                    self.calls.diagnosed(row['id'], stage, 'upstream_http_error', status, request_id)
                    if async_mode:
                        self.finish(row['id'], None, reason_code='upstream_http_error', error_detail=f'HTTP {status}')
        except ProxyUnavailable:
            self.calls.diagnosed(row['id'], 'prepare', 'proxy_unavailable')
            self.calls.rejected(row['id'], reason='proxy_unavailable' if async_mode else None)
            if not async_mode:
                raise Conflict('proxy_unavailable') from None
        except UpstreamGenerationFailed as exc:
            self.finish(row['id'], None, reason_code=exc.reason_code, provider_id=exc.provider_id, error_detail=exc.detail)
        except httpx.TimeoutException:
            self.calls.diagnosed(row['id'], stage, 'upstream_timeout', status, request_id)
            if async_mode:
                self.finish(row['id'], None, reason_code='upstream_timeout', error_detail='上游生图轮询超时')
        except httpx.HTTPError:
            self.calls.diagnosed(row['id'], stage, 'upstream_transport_error', status, request_id)
            if async_mode:
                self.finish(row['id'], None, reason_code='upstream_transport_error', error_detail='上游网络连接异常')
        except (ValueError, TypeError, KeyError, AttributeError, OSError, Image.DecompressionBombError):
            self.calls.diagnosed(row['id'], stage, 'invalid_image_response', status, request_id)
            if async_mode:
                self.finish(row['id'], None, reason_code='invalid_image_response', error_detail='上游图像下载或解码失败')

    def submit(self, organization, caller, operation, task, model, value, account, ceiling):
        row, fresh, norm_value, resolved_model = self.prepare(
            organization, caller, operation, task, model, value, account, ceiling,
            source='mcp', initial_state='acceptance_unknown',
        )
        if not fresh:
            return self.calls.project(row)
        self.execute_reserved(organization, row, norm_value, resolved_model, async_mode=False)
        return self.calls.project(self.calls.get(organization, row['id'], caller))

    def finish(self, call_id, output, *, reason_code=None, provider_id=None, error_detail=None):
        timestamp = now()
        error_json = json.dumps({'code': reason_code, 'message': error_detail}, ensure_ascii=False) if error_detail else None
        thumb = None
        if output is not None and isinstance(output, dict) and output.get('data'):
            try:
                thumb = make_webp_thumb(output['data'], max_edge=360, quality=82)
            except Exception:
                thumb = None
        with self.calls.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT state FROM channel_calls WHERE id=?', (call_id,)).fetchone()
            if row is None or row['state'] in {'completed', 'failed', 'rejected'}:
                return
            if output is not None:
                encrypted = self.calls.store.cipher.encrypt(json.dumps(output).encode())
                db.execute('INSERT OR REPLACE INTO channel_results VALUES (?,?,?)', (call_id, encrypted, timestamp))
                db.execute("UPDATE channel_calls SET state='completed',accepted=1,"
                           "provider_request_id=COALESCE(?,provider_request_id),"
                           "thumb_data_url=COALESCE(?,thumb_data_url),"
                           "updated_at=?,finished_at=?,revision=revision+1 WHERE id=?",
                           (provider_id, thumb, timestamp, timestamp, call_id))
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
