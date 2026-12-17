"""Upstream Image MCP single-source-of-truth (SSOT) client for APIMart workbench."""
from __future__ import annotations

import base64
from decimal import Decimal
import io
import json
import os
from pathlib import Path
import re
import uuid

import httpx
from PIL import Image

from .calls import _sanitize_sref_value
from .execution import (
    ASPECT_RATIOS,
    ESTIMATED_COST_USD,
    SPEEDS,
    _INLINE_CW,
    _INLINE_DRAFT,
    _INLINE_STYLE_RAW,
    _INLINE_THINKING,
    _image_weight,
    _optional_bool,
    _optional_https_url,
    _optional_int,
    _optional_sref,
    _optional_text,
)
from .image import _normalize_pil_mode, make_webp_thumb, parse_data_url

DEFAULT_IMAGE_MCP_URL = 'http://image-mcp-server.verdantflare-app.svc.cluster.local:8000'
MAX_SSOT_RAW_BYTES = 2_800_000
MAX_SSOT_DATA_URL_BYTES = 3_750_000
IDENTITY_RE = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')
FORWARDED_IDENTITY_HEADERS = (
    'X-User-Id',
    'X-Organization-Id',
    'X-Station-Id',
    'X-VF-Include-NSFW',
)


class ImageMCPError(Exception):
    def __init__(self, code: str, status: int = 400):
        super().__init__(code)
        self.code = _normalize_error_code(code)
        self.status = status


def _normalize_error_code(raw: object) -> str:
    cleaned = re.sub(r'[^A-Za-z0-9_]+', '_', str(raw or '')).strip('_').lower()
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f'err_{cleaned}' if cleaned else 'request_failed'
    return cleaned[:64]


def extract_identity_headers(headers) -> dict[str, str]:
    forwarded: dict[str, str] = {}
    for name in FORWARDED_IDENTITY_HEADERS:
        val = headers.get(name, '')
        if isinstance(val, str) and val.strip():
            forwarded[name] = val.strip()
    return forwarded


def compress_raw_under_cap(
    raw_bytes: bytes,
    *,
    max_raw_bytes: int = MAX_SSOT_RAW_BYTES,
    max_data_url_bytes: int = MAX_SSOT_DATA_URL_BYTES,
) -> dict:
    with Image.open(io.BytesIO(raw_bytes)) as src:
        src.load()
        base_im = _normalize_pil_mode(src)
        last: dict | None = None
        for edge, quality in (
            (None, 95),
            (None, 88),
            (2560, 90),
            (2048, 90),
            (2048, 82),
            (1600, 76),
            (1280, 70),
            (1024, 64),
        ):
            work = base_im.copy()
            if edge is not None and max(work.width, work.height) > edge:
                work.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            buf = io.BytesIO()
            work.save(buf, format='WEBP', quality=quality, method=4)
            out_bytes = buf.getvalue()
            data_url = 'data:image/webp;base64,' + base64.b64encode(out_bytes).decode('ascii')
            last = {
                'mime_type': 'image/webp',
                'width': work.width,
                'height': work.height,
                'data_url': data_url,
            }
            if len(out_bytes) <= max_raw_bytes and len(data_url) <= max_data_url_bytes:
                return last
        return last  # type: ignore[return-value]


class ImageMCPClient:
    def __init__(
        self,
        calls,
        *,
        url: str | None = None,
        token: str | None = None,
        client: httpx.Client | None = None,
    ):
        self.calls = calls
        explicit_url = url is not None and bool(str(url).strip())
        raw_url = url if explicit_url else os.environ.get('IMAGE_MCP_URL', DEFAULT_IMAGE_MCP_URL)
        self.base_url = (str(raw_url or DEFAULT_IMAGE_MCP_URL)).strip().rstrip('/')
        raw_token = token if token is not None else os.environ.get('IMAGE_MCP_BEARER_TOKEN', '')
        self.token = str(raw_token or '').strip()
        self.enabled = bool(self.token) or explicit_url
        self._owns_client = client is None
        self.client = client or httpx.Client(follow_redirects=False, timeout=30.0, trust_env=False)

    def close(self) -> None:
        if self._owns_client:
            self.client.close()

    def _build_headers(self, identity_headers: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {'Accept': 'application/json'}
        if self.token:
            headers['Authorization'] = f'Bearer {self.token}'
        if identity_headers:
            for name in FORWARDED_IDENTITY_HEADERS:
                val = identity_headers.get(name, '').strip()
                if val:
                    headers[name] = val
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        identity_headers: dict[str, str] | None = None,
        json_body: dict | None = None,
        data: dict | None = None,
        files: dict | None = None,
        timeout: float = 30.0,
    ) -> dict:
        headers = self._build_headers(identity_headers)
        try:
            resp = self.client.request(
                method,
                f'{self.base_url}{path}',
                headers=headers,
                json=json_body,
                data=data,
                files=files,
                timeout=timeout,
                follow_redirects=False,
            )
        except httpx.TimeoutException as exc:
            raise ImageMCPError('upstream_timeout', 504) from exc
        except httpx.HTTPError as exc:
            raise ImageMCPError('image_mcp_unavailable', 503) from exc

        parsed: dict = {}
        if resp.content:
            try:
                loaded = resp.json()
                if isinstance(loaded, dict):
                    parsed = loaded
            except ValueError:
                parsed = {}

        if resp.status_code >= 400:
            raw_err = (
                parsed.get('error')
                or parsed.get('error_code')
                or parsed.get('code')
                or ('not_found' if resp.status_code == 404 else 'request_failed')
            )
            raise ImageMCPError(str(raw_err), resp.status_code)
        return parsed

    def resolve_default_project_id(
        self,
        identity_headers: dict[str, str] | None,
        tasks_sample: list[dict] | None = None,
        *,
        query_limit: int = 5,
        fallback: str = 'default',
    ) -> str:
        for item in tasks_sample or []:
            if isinstance(item, dict):
                pid = str(item.get('project_id') or '').strip()
                if pid:
                    return pid
        try:
            doc = self._request_json(
                'POST',
                '/api/tasks/query',
                identity_headers=identity_headers,
                json_body={'limit': query_limit},
            )
            for item in doc.get('tasks') or []:
                if isinstance(item, dict):
                    pid = str(item.get('project_id') or '').strip()
                    if pid:
                        return pid
        except ImageMCPError:
            pass
        return fallback

    def _lookup_local_calls(self, organization: str, task_ids: list[str]) -> dict[str, dict]:
        unique_ids = list(dict.fromkeys(tid for tid in task_ids if isinstance(tid, str) and tid))
        if not unique_ids:
            return {}
        placeholders = ','.join('?' for _ in unique_ids)
        sql = (
            'SELECT c.id, c.task_id, c.account_id, c.budget_amount, c.settlement_amount, '
            'c.settlement_source, c.params_json, c.source, c.reason_code, '
            'a.name AS account_name, a.status AS account_status '
            f'FROM channel_calls c LEFT JOIN channel_accounts a '
            'ON a.id = c.account_id AND a.organization_id = c.organization_id '
            f'WHERE c.organization_id = ? AND c.task_id IN ({placeholders}) '
            'ORDER BY c.created_at ASC, c.id ASC'
        )
        with self.calls.store.connect() as db:
            rows = db.execute(sql, [organization, *unique_ids]).fetchall()
        out: dict[str, dict] = {}
        for row in rows:
            d = dict(row)
            out[d['task_id']] = d
        return out

    def search_works(
        self,
        organization: str,
        identity_headers: dict[str, str] | None,
        *,
        search: str = '',
        limit: int = 100,
        offset: int = 0,
        model_id: str | None = None,
        operation: str | None = None,
        state: str | None = None,
        account: str | None = None,
        source: str | None = None,
        media: str | None = None,
        **_,
    ) -> dict:
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 200:
            raise ValueError('invalid_pagination')
        if media not in {None, '', 'image', 'video', 'music', 'speech'}:
            raise ValueError('invalid_media')
        if operation not in {None, '', 'generate', 'edit', 'image.generate', 'image.edit'}:
            raise ValueError('invalid_filter')
        if media and media != 'image':
            return {
                'schema_version': 1,
                'items': [],
                'total': 0,
                'default_project_id': self.resolve_default_project_id(identity_headers, fallback='default'),
            }

        req_limit = min(int(limit or 100), 200)
        req_offset = int(offset or 0)
        q = (search or '').strip()
        query_payload: dict = {
            'engine': 'apimart',
            'limit': req_limit,
            'offset': req_offset,
            'cleanup_summary': True,
            **({'q': q} if q else {}),
        }
        try:
            doc = self._request_json(
                'POST',
                '/api/tasks/query',
                identity_headers=identity_headers,
                json_body=query_payload,
            )
            raw_tasks = list(doc.get('tasks') or [])
        except ImageMCPError as exc:
            if req_limit > 100 and exc.status == 400:
                first_payload = {**query_payload, 'limit': 100}
                doc = self._request_json(
                    'POST',
                    '/api/tasks/query',
                    identity_headers=identity_headers,
                    json_body=first_payload,
                )
                raw_tasks = list(doc.get('tasks') or [])
                if doc.get('has_more') or len(raw_tasks) == 100:
                    second_payload = {
                        'engine': 'apimart',
                        'limit': min(req_limit - 100, 100),
                        'offset': req_offset + 100,
                        'cleanup_summary': False,
                        **({'q': q} if q else {}),
                    }
                    doc2 = self._request_json(
                        'POST',
                        '/api/tasks/query',
                        identity_headers=identity_headers,
                        json_body=second_payload,
                    )
                    raw_tasks.extend(doc2.get('tasks') or [])
            else:
                raise

        cand_by_id = {
            str(c['task_id']): c
            for c in (doc.get('cleanup_candidates') or [])
            if isinstance(c, dict) and c.get('task_id')
        }
        task_ids = [
            str(t['task_id'])
            for t in raw_tasks
            if isinstance(t, dict) and t.get('task_id')
        ]
        local_by_task = self._lookup_local_calls(organization, task_ids)

        items: list[dict] = []
        for t in raw_tasks:
            if not isinstance(t, dict) or not t.get('task_id'):
                continue
            req_p = t.get('request_params') if isinstance(t.get('request_params'), dict) else {}
            task_id = str(t['task_id'])
            local_row = local_by_task.get(task_id)
            local_params: dict = {}
            if local_row and local_row.get('params_json'):
                try:
                    loaded_lp = json.loads(local_row['params_json'])
                    if isinstance(loaded_lp, dict):
                        local_params = loaded_lp
                except (ValueError, TypeError):
                    local_params = {}

            project_id = str(t.get('project_id') or '')
            outputs = t.get('outputs') if isinstance(t.get('outputs'), list) else []
            artifact_id = str(
                t.get('artifact_id')
                or (outputs[0].get('artifact_id') if outputs and isinstance(outputs[0], dict) else '')
                or ''
            )
            prompt = str(req_p.get('prompt') or t.get('prompt_preview') or t.get('title') or '')
            m_id = str(t.get('model') or req_p.get('model') or 'midjourney-v8.2')
            raw_act = str(
                req_p.get('action')
                or ('edit' if req_p.get('source_artifact_id') else 'generate')
            ).strip().lower()
            action = 'edit' if raw_act == 'edit' else 'generate'
            op_name = 'image.edit' if action == 'edit' else 'image.generate'

            status = str(t.get('status') or 'queued').strip().lower()
            if status == 'completed':
                mapped_state = 'completed'
            elif status in ('failed', 'canceled'):
                mapped_state = 'failed'
            elif status == 'queued':
                mapped_state = 'queued'
            else:
                mapped_state = 'running'

            cand = cand_by_id.get(task_id)
            if status == 'failed' or (cand is not None and cand.get('status') == 'failed'):
                cleanup_kind = 'failed'
            elif cand is not None and cand.get('status') != 'failed':
                cleanup_kind = 'review'
            else:
                cleanup_kind = ''

            speed_val = str(req_p.get('speed') or local_params.get('speed') or 'fast').strip().lower()
            if speed_val not in ESTIMATED_COST_USD:
                speed_val = 'fast'
            default_est = format(ESTIMATED_COST_USD[speed_val], 'f')
            settlement_amt = local_row.get('settlement_amount') if local_row else None
            budget_amt = local_row.get('budget_amount') if local_row else None
            estimated_cost = settlement_amt or budget_amt or default_est
            settlement_src = local_row.get('settlement_source', 'unknown') if local_row else 'unknown'
            acc_id = (local_row.get('account_id') if local_row else None) or req_p.get('channel_account_id') or None

            raw_sref = req_p.get('sref')
            clean_sref = _sanitize_sref_value(raw_sref) if raw_sref else None
            ref_aids = [
                str(x).strip()
                for x in (req_p.get('reference_artifact_ids') or [])
                if isinstance(x, str) and x.strip()
            ]
            params_obj = {
                'aspect_ratio': req_p.get('aspect_ratio') or local_params.get('aspect_ratio') or '1:1',
                'speed': speed_val,
                'selected_model': req_p.get('selected_model'),
                'style_references': req_p.get('style_references') or [],
                'stylize': req_p.get('stylize'),
                'chaos': req_p.get('chaos'),
                'weird': req_p.get('weird'),
                'seed': req_p.get('seed'),
                'negative_prompt': req_p.get('negative_prompt'),
                'sref': clean_sref,
                'sw': req_p.get('sw'),
                'iw': req_p.get('iw'),
                'personalize': req_p.get('personalize'),
                'raw': bool(req_p.get('raw')) if req_p.get('raw') is not None else bool(local_params.get('raw', False)),
                'hd': bool(req_p.get('hd')) if req_p.get('hd') is not None else (
                    True if req_p.get('quality') == 'hd' else bool(local_params.get('hd', False))
                ),
                'thinking': bool(req_p.get('thinking')) if req_p.get('thinking') is not None else False,
                'source_artifact_id': req_p.get('source_artifact_id') or None,
                'reference_artifact_ids': ref_aids,
            }

            err_text = t.get('error')
            error_obj = {'message': str(err_text)} if isinstance(err_text, str) and err_text else None
            reason_code = (
                t.get('error_code')
                or (local_row.get('reason_code') if local_row else None)
                or (err_text if isinstance(err_text, str) and re.fullmatch(r'[a-z][a-z0-9_]{0,63}', err_text) else None)
            )
            idem_key = str(t.get('idempotency_key') or '')
            item_source = (
                (local_row.get('source') if local_row else None)
                or ('studio_ui' if idem_key.startswith('ui-') else 'mcp')
            )

            work_item = {
                'schema_version': 1,
                'call_id': task_id,
                'task_id': task_id,
                'project_id': project_id,
                'artifact_id': artifact_id,
                'account_id': acc_id,
                'account_name': local_row.get('account_name') if local_row else None,
                'account_status': local_row.get('account_status') if local_row else None,
                'model_id': m_id,
                'media': 'image',
                'action': action,
                'operation': op_name,
                'status': status,
                'state': mapped_state,
                'cleanup_kind': cleanup_kind,
                'gallery_hidden': False,
                'prompt': prompt,
                'params': params_obj,
                'source': item_source,
                'thumb_data_url': None,
                'output_count': (
                    max(1, min(4, int(t.get('received_count') or len(outputs) or 1)))
                    if mapped_state == 'completed'
                    else 0
                ),
                'input_thumbs': [],
                'estimated_cost': estimated_cost,
                'settlement_amount': settlement_amt,
                'budget': {
                    'amount': budget_amt or estimated_cost,
                    'unit': 'USD',
                    'source': 'local' if budget_amt else 'estimated',
                },
                'settlement': {
                    'amount': settlement_amt,
                    'unit': 'USD',
                    'source': settlement_src,
                },
                'reason_code': reason_code,
                'error': error_obj,
                'duration_seconds': t.get('duration_seconds'),
                'created_at': t.get('created_at') or '',
                'updated_at': t.get('updated_at') or t.get('created_at') or '',
            }

            if model_id and work_item['model_id'] != model_id:
                continue
            if operation:
                want_act = 'edit' if operation in ('edit', 'image.edit') else 'generate'
                if work_item['action'] != want_act:
                    continue
            if state and work_item['state'] != state and work_item['status'] != state:
                continue
            if account and work_item['account_id'] != account:
                continue
            if source and work_item['source'] != source:
                continue
            items.append(work_item)

        has_local_filter = bool(model_id or operation or state or account or source)
        total_val = len(items) if has_local_filter else int(doc.get('total', len(items)))
        default_project_id = self.resolve_default_project_id(
            identity_headers,
            raw_tasks,
            query_limit=5,
            fallback='default',
        )
        return {
            'schema_version': 1,
            'items': items,
            'total': total_val,
            'default_project_id': default_project_id,
        }

    def fetch_media(
        self,
        identity_headers: dict[str, str] | None,
        *,
        artifact_id: str | None = None,
        task_id: str | None = None,
        kind: str = 'output',
        index: int = 0,
        thumb: bool = False,
    ) -> dict:
        if kind not in {'output', 'input'} or type(index) is not int or not 0 <= index < 4 or type(thumb) is not bool:
            raise ImageMCPError('invalid_request', 400)
        aid = str(artifact_id or '').strip()
        tid = str(task_id or '').strip()
        if not aid and not tid:
            raise ImageMCPError('invalid_request', 400)

        if not aid:
            task_doc = self._request_json('GET', f'/api/tasks/{tid}', identity_headers=identity_headers)
            req_p = task_doc.get('request_params') if isinstance(task_doc.get('request_params'), dict) else {}
            if kind == 'input':
                raw_inputs = [
                    req_p.get('source_artifact_id'),
                    *(req_p.get('reference_artifact_ids') or []),
                ]
                input_ids = [str(x).strip() for x in raw_inputs if isinstance(x, str) and x.strip()]
                if index >= len(input_ids):
                    raise ImageMCPError('input_not_found', 404)
                aid = input_ids[index]
            else:
                outputs = task_doc.get('outputs') if isinstance(task_doc.get('outputs'), list) else []
                if index > 0:
                    if index < len(outputs) and isinstance(outputs[index], dict):
                        aid = str(outputs[index].get('artifact_id') or '').strip()
                else:
                    aid = str(
                        task_doc.get('artifact_id')
                        or (outputs[0].get('artifact_id') if outputs and isinstance(outputs[0], dict) else '')
                        or ''
                    ).strip()
                if not aid:
                    raise ImageMCPError('result_not_available', 404)

        if thumb:
            thumb_doc = self._request_json(
                'GET',
                f'/api/artifacts/{aid}/thumbnail/320',
                identity_headers=identity_headers,
            )
            media_type = str(thumb_doc.get('media_type') or 'image/webp')
            data_b64 = re.sub(r'\s+', '', str(thumb_doc.get('data_b64') or ''))
            if not data_b64:
                raise ImageMCPError('invalid_image_response', 502)
            out = {
                'schema_version': 1,
                'artifact_id': aid,
                'mime_type': media_type,
                'data_url': f'data:{media_type};base64,{data_b64}',
            }
            if tid:
                out['call_id'] = tid
            return out

        first_chunk = self._request_json(
            'GET',
            f'/api/artifacts/{aid}/chunk/0',
            identity_headers=identity_headers,
        )
        media_type = str(first_chunk.get('media_type') or 'image/png')
        total_chunks = max(1, int(first_chunk.get('total_chunks') or 1))
        raw_parts = [base64.b64decode(re.sub(r'\s+', '', str(first_chunk.get('data_b64') or '')))]
        for chunk_idx in range(1, total_chunks):
            part_doc = self._request_json(
                'GET',
                f'/api/artifacts/{aid}/chunk/{chunk_idx}',
                identity_headers=identity_headers,
            )
            raw_parts.append(base64.b64decode(re.sub(r'\s+', '', str(part_doc.get('data_b64') or ''))))
        raw_bytes = b''.join(raw_parts)
        if not raw_bytes:
            raise ImageMCPError('invalid_image_response', 502)

        if len(raw_bytes) <= MAX_SSOT_RAW_BYTES:
            b64 = base64.b64encode(raw_bytes).decode('ascii')
            width: int | None = None
            height: int | None = None
            try:
                with Image.open(io.BytesIO(raw_bytes)) as im:
                    width, height = im.size
            except Exception:
                width, height = None, None
            out = {
                'schema_version': 1,
                'artifact_id': aid,
                'mime_type': media_type,
                'data_url': f'data:{media_type};base64,{b64}',
            }
            if tid:
                out['call_id'] = tid
            if width and height:
                out['width'] = width
                out['height'] = height
            return out

        compressed = compress_raw_under_cap(raw_bytes)
        out = {
            'schema_version': 1,
            'artifact_id': aid,
            **compressed,
        }
        if tid:
            out['call_id'] = tid
        return out

    def cleanup_works(self, identity_headers: dict[str, str] | None, items: list[dict]) -> dict:
        clean_review = any(i.get('kind') == 'review' for i in items)
        clean_failed = any(i.get('kind') == 'failed' for i in items)
        task_ids = [str(i.get('task_id') or i.get('call_id')) for i in items]
        res = self._request_json(
            'POST',
            '/api/tasks/cleanup',
            identity_headers=identity_headers,
            json_body={
                'engine': 'apimart',
                'clean_unknown': clean_review,
                'clean_failed': clean_failed,
                'task_ids': task_ids,
            },
        )
        recovered = int(res.get('recovered_count', 0) or 0)
        cleaned_unknown = int(res.get('cleaned_unknown_count', 0) or 0)
        cleaned_failed = int(res.get('cleaned_failed_count', 0) or 0)
        removed = cleaned_unknown + cleaned_failed
        kept = max(0, len(task_ids) - recovered - removed)
        return {
            'schema_version': 1,
            'recovered': recovered,
            'removed': removed,
            'kept': kept,
        }

    def upload_input(
        self,
        identity_headers: dict[str, str] | None,
        *,
        data_url: str,
        filename: str | None = None,
        project_id: str | None = None,
    ) -> dict:
        try:
            parsed = parse_data_url(data_url, source=True)
        except ValueError as err:
            raise ImageMCPError(str(err) or 'invalid_image', 400) from None
        mime_type = parsed['mime_type']
        raw_bytes = base64.b64decode(parsed['data'])
        thumb = make_webp_thumb(raw_bytes, max_edge=240, quality=80)
        used_project_id = (project_id or '').strip() or self.resolve_default_project_id(
            identity_headers,
            query_limit=10,
            fallback='default',
        )
        ext = {'image/png': 'png', 'image/jpeg': 'jpg', 'image/webp': 'webp'}.get(mime_type, 'png')
        safe_name = Path(filename.strip()).name if isinstance(filename, str) and filename.strip() else f'reference.{ext}'
        if not safe_name or safe_name in {'.', '..'}:
            safe_name = f'reference.{ext}'

        res = self._request_json(
            'POST',
            '/api/artifacts/upload',
            identity_headers=identity_headers,
            data={'project_id': used_project_id},
            files={'file': (safe_name, raw_bytes, mime_type)},
        )
        art = res.get('artifact') if isinstance(res.get('artifact'), dict) else res
        aid = str(art.get('artifact_id') or res.get('artifact_id') or '').strip()
        if not aid:
            raise ImageMCPError('invalid_artifact_response', 502)
        final_project = str(res.get('project_id') or art.get('project_id') or used_project_id)
        return {
            'schema_version': 1,
            'input_id': aid,
            'artifact_id': aid,
            'project_id': final_project,
            'mime': mime_type,
            'mime_type': mime_type,
            'thumb_data_url': thumb,
        }

    def submit_work(
        self,
        identity_headers: dict[str, str] | None,
        raw: dict,
        *,
        header_idem: str = '',
        allowed_models: set[str],
    ) -> tuple[dict, int]:
        allowed_top = {
            'selected_model',
            'operation_id',
            'project_id',
            'account_id',
            'model_id',
            'action',
            'mode',
            'prompt',
            'params',
            'inputs',
            'input_ids',
            'artifact_ids',
            'budget_limit',
        }
        if not isinstance(raw, dict) or set(raw) - allowed_top:
            raise ImageMCPError('invalid_request', 400)

        operation_id = raw.get('operation_id') or header_idem
        if not isinstance(operation_id, str) or not IDENTITY_RE.fullmatch(operation_id):
            raise ImageMCPError('invalid_identity', 400)
        if header_idem and header_idem != operation_id:
            raise ImageMCPError('idempotency_key_mismatch', 400)

        raw_account = raw.get('account_id')
        if raw_account in (None, '', 'default'):
            account_id = None
        else:
            try:
                account_id = str(uuid.UUID(str(raw_account)))
            except (ValueError, TypeError):
                raise ImageMCPError('invalid_account_request', 400) from None

        action = raw.get('action') if raw.get('action') is not None else raw.get('mode', 'generate')
        if action not in {'generate', 'edit'}:
            raise ImageMCPError('unsupported_parameter', 400)

        model_id = raw.get('model_id') or 'midjourney-v8.2'
        if not isinstance(model_id, str) or model_id not in allowed_models:
            raise ImageMCPError('capability_not_supported', 400)
        if action == 'edit' and model_id == 'midjourney-v9':
            raise ImageMCPError('capability_not_supported', 400)

        selected = raw.get('selected_model', model_id)
        if selected != model_id and not (action == 'edit' and selected == 'midjourney-v9' and model_id == 'midjourney-v8.2'):
            raise ImageMCPError('unsupported_parameter', 400)
        prompt = raw.get('prompt')
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 16000:
            raise ImageMCPError('invalid_prompt', 400)
        prompt = prompt.strip()
        if action == 'edit' and _INLINE_DRAFT.search(prompt):
            raise ImageMCPError('unsupported_parameter', 400)
        if model_id in ('midjourney-v9', 'midjourney-v8.2') and _INLINE_STYLE_RAW.search(prompt):
            raise ImageMCPError('unsupported_parameter', 400)

        params = raw.get('params') if raw.get('params') is not None else {}
        if not isinstance(params, dict):
            raise ImageMCPError('invalid_payload', 400)
        allowed_params = {
            'project_id',
            'aspect_ratio',
            'speed',
            'raw',
            'hd',
            'thinking',
            'stylize',
            'weird',
            'chaos',
            'seed',
            'style_references',
            'sref',
            'sw',
            'iw',
            'cref',
            'cw',
            'negative_prompt',
            'personalize',
            'budget_limit',
            'upscale',
            'upscale_index',
        }
        if set(params) - allowed_params:
            raise ImageMCPError('unsupported_parameter', 400)

        parsed_params: dict = {}
        int_fields = {'stylize', 'weird', 'chaos', 'seed', 'sw', 'cw', 'upscale_index'}
        for key, val in params.items():
            if val is None or val == '':
                continue
            if key == 'sw' and not params.get('style_references') and not params.get('sref') and '--sref' not in prompt:
                continue
            if key in int_fields and isinstance(val, str):
                stripped = val.strip()
                if not stripped:
                    continue
                if stripped.lstrip('-').isdigit():
                    val = int(stripped)
                else:
                    raise ImageMCPError('unsupported_parameter', 400)
            parsed_params[key] = val

        aspect_ratio = parsed_params.get('aspect_ratio', '16:9')
        if not isinstance(aspect_ratio, str) or aspect_ratio not in ASPECT_RATIOS:
            raise ImageMCPError('unsupported_parameter', 400)
        speed = parsed_params.get('speed', 'fast')
        if not isinstance(speed, str) or speed.lower() not in SPEEDS:
            raise ImageMCPError('unsupported_parameter', 400)
        speed = speed.lower()

        try:
            stylize = _optional_int(parsed_params.get('stylize'), 0, 1000)
            chaos = _optional_int(parsed_params.get('chaos'), 0, 100)
            weird = _optional_int(parsed_params.get('weird'), 0, 3000)
            seed = _optional_int(parsed_params.get('seed'), 0, 4294967295)
            negative_prompt = _optional_text(parsed_params.get('negative_prompt'), 2000)
            sref = _optional_sref(parsed_params.get('sref'))
            if isinstance(sref, list):
                sref = ' '.join(sref)
            iw = _image_weight(parsed_params.get('iw'), model_id)
            sw = _optional_int(parsed_params.get('sw'), 0, 1000)
            cref = _optional_https_url(parsed_params.get('cref'), 'cref')
            cw = _optional_int(parsed_params.get('cw'), 0, 100)
            personalize = _optional_text(parsed_params.get('personalize'), 512)
            hd = _optional_bool(parsed_params.get('hd'))
            raw_flag = _optional_bool(parsed_params.get('raw'))
            thinking = _optional_bool(parsed_params.get('thinking'))
            upscale_index = _optional_int(parsed_params.get('upscale_index'), 1, 4)
        except ValueError as err:
            raise ImageMCPError(str(err) or 'unsupported_parameter', 400) from None

        if model_id != 'midjourney-v9' and (thinking is True or _INLINE_THINKING.search(prompt)):
            raise ImageMCPError('unsupported_parameter', 400)
        if model_id == 'midjourney-niji-8' and (cref is not None or cw is not None or _INLINE_CW.search(prompt)):
            raise ImageMCPError('unsupported_parameter', 400)

        raw_upscale = parsed_params.get('upscale')
        upscale: bool | None = None
        if raw_upscale is not None:
            if isinstance(raw_upscale, bool):
                upscale = raw_upscale
            elif isinstance(raw_upscale, str) and raw_upscale.strip().lower() in {'2k', '4k', 'true', '1', 'yes'}:
                upscale = True
            elif isinstance(raw_upscale, str) and raw_upscale.strip().lower() in {'false', '0', 'no'}:
                upscale = False
            else:
                raise ImageMCPError('unsupported_parameter', 400)

        raw_project = raw.get('project_id')
        if raw_project in (None, ''):
            raw_project = parsed_params.get('project_id')
        if raw_project is not None and not isinstance(raw_project, str):
            raise ImageMCPError('invalid_request', 400)
        used_project_id = (str(raw_project or '').strip()) or self.resolve_default_project_id(
            identity_headers,
            query_limit=10,
            fallback='default',
        )

        # Collect and resolve reference image artifact IDs
        raw_inputs = raw.get('inputs')
        raw_direct_ids = raw.get('artifact_ids') if raw.get('artifact_ids') is not None else raw.get('input_ids')
        resolved_ids: list[str] = []
        if raw_direct_ids is not None:
            if raw_inputs is not None or not isinstance(raw_direct_ids, list) or len(raw_direct_ids) > 4:
                raise ImageMCPError('invalid_references', 400)
            for item_id in raw_direct_ids:
                if not isinstance(item_id, str) or not item_id.strip():
                    raise ImageMCPError('invalid_references', 400)
                resolved_ids.append(item_id.strip())
        elif raw_inputs is not None:
            if not isinstance(raw_inputs, list) or len(raw_inputs) > 4:
                raise ImageMCPError('invalid_references', 400)
            for item in raw_inputs:
                if isinstance(item, str) and item.strip():
                    resolved_ids.append(item.strip())
                    continue
                if not isinstance(item, dict):
                    raise ImageMCPError('invalid_references', 400)
                if set(item) == {'artifact_id'}:
                    aid = item['artifact_id']
                    if not isinstance(aid, str) or not aid.strip():
                        raise ImageMCPError('invalid_references', 400)
                    resolved_ids.append(aid.strip())
                elif set(item) == {'input_id'}:
                    iid = item['input_id']
                    if not isinstance(iid, str) or not iid.strip():
                        raise ImageMCPError('invalid_references', 400)
                    resolved_ids.append(iid.strip())
                elif 'source_call_id' in item and set(item) <= {'source_call_id', 'output_idx'}:
                    cid = item['source_call_id']
                    out_idx = item.get('output_idx', 0)
                    if not isinstance(cid, str) or not cid.strip() or type(out_idx) is not int or not 0 <= out_idx < 4:
                        raise ImageMCPError('invalid_references', 400)
                    tdoc = self._request_json('GET', f"/api/tasks/{cid.strip()}", identity_headers=identity_headers)
                    t_outs = tdoc.get('outputs') if isinstance(tdoc.get('outputs'), list) else []
                    chosen_out = t_outs[out_idx] if out_idx < len(t_outs) and isinstance(t_outs[out_idx], dict) else None
                    aid = str(
                        (chosen_out.get('artifact_id') if chosen_out else '')
                        or (tdoc.get('artifact_id') if out_idx == 0 else '')
                        or ''
                    ).strip()
                    if not aid:
                        raise ImageMCPError('result_not_available', 404)
                    resolved_ids.append(aid)
                elif set(item) == {'data_url'}:
                    uploaded = self.upload_input(
                        identity_headers,
                        data_url=item['data_url'],
                        project_id=used_project_id,
                    )
                    resolved_ids.append(uploaded['artifact_id'])
                else:
                    raise ImageMCPError('invalid_references', 400)

        if action == 'edit' and not (1 <= len(resolved_ids) <= 4):
            raise ImageMCPError('invalid_references', 400)

        task_payload: dict = {
            'engine': 'apimart',
            'project_id': used_project_id,
            'idempotency_key': operation_id,
            'model': model_id,
            'action': 'edit' if action == 'edit' else 'generate',
            'prompt': prompt,
            'aspect_ratio': aspect_ratio,
            'speed': speed,
        }
        for key, val in (
            ('stylize', stylize),
            ('chaos', chaos),
            ('weird', weird),
            ('seed', seed),
            ('negative_prompt', negative_prompt),
            ('style_references', parsed_params.get('style_references')),
            ('sref', sref),
            ('sw', sw),
            ('iw', iw),
            ('cref', cref),
            ('cw', cw),
            ('personalize', personalize),
            ('hd', hd),
            ('raw', raw_flag),
            ('thinking', thinking),
            ('upscale', upscale),
            ('upscale_index', upscale_index),
        ):
            if val is not None:
                task_payload[key] = val

        if 'selected_model' in raw:
            task_payload['selected_model'] = selected
        ceiling = parsed_params.get('budget_limit')
        if ceiling in (None, ''):
            ceiling = raw.get('budget_limit')
        if ceiling not in (None, ''):
            task_payload['budget_limit'] = str(ceiling).strip()
        if account_id:
            task_payload['channel_account_id'] = account_id

        if action == 'edit':
            task_payload['source_artifact_id'] = resolved_ids[0]
            if len(resolved_ids) > 1:
                task_payload['reference_artifact_ids'] = resolved_ids[1:]
        elif resolved_ids:
            task_payload['reference_artifact_ids'] = resolved_ids

        created = self._request_json(
            'POST',
            '/api/tasks',
            identity_headers=identity_headers,
            json_body=task_payload,
        )
        created_task_id = str(created.get('task_id') or '').strip()
        if not created_task_id:
            raise ImageMCPError('invalid_task_response', 502)
        created_state = str(created.get('status') or 'queued').strip()
        status_code = 200 if created_state == 'completed' else 201
        return {
            'schema_version': 1,
            'call_id': created_task_id,
            'task_id': created_task_id,
            'project_id': str(created.get('project_id') or used_project_id),
            'state': created_state,
        }, status_code
