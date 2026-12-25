"""Studio-only management listener and Image MCP execution listener for APIMart."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import hmac
import json
import os
import re
import uuid
from pathlib import Path
from contextlib import contextmanager

import httpx
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
import uvicorn

from . import __version__
from .accounts import Accounts
from .capabilities import capabilities_document
from .profile import origin, usage
from .store import Store, Conflict
from .calls import Calls
from .execution import Execution, ESTIMATED_COST_USD
from .image import parse_data_url
from .image_mcp import ImageMCPClient, ImageMCPError, extract_identity_headers
from .dashboard import DashboardAssets
from .ownership import execution_owner
from .discovery_lifecycle import configured_publisher, PublicationLifetime, serve_owned_servers
from .proxy import NetworkProxies, ProxyUnavailable, proxy_reference

IDENTITY = re.compile(r'[A-Za-z0-9][A-Za-z0-9._:-]{0,127}')


class APIError(Exception):
    def __init__(self, code, status=400):
        self.code, self.status = code, status


def response(data, status=200):
    if status >= 400:
        code = str(data.get('error', '')).upper()
        data = {**data, 'code': code if re.fullmatch(r'[A-Z][A-Z0-9_]{0,63}', code) else 'REQUEST_FAILED'}
    return JSONResponse(data, status_code=status, headers={'Cache-Control': 'no-store'})


def requested_proxy(value):
    """Malformed management input is 400; unavailable Network references are 503."""
    try:
        return proxy_reference(value)
    except ProxyUnavailable:
        raise ValueError('invalid_proxy_reference') from None


async def body(request, limit=32768):
    chunks = bytearray()
    async for chunk in request.stream():
        chunks.extend(chunk)
        if len(chunks) > limit:
            raise APIError('request_too_large', 413)

    def unique(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError('duplicate_key')
            result[key] = value
        return result

    value = json.loads(chunks, object_pairs_hook=unique)
    if not isinstance(value, dict):
        raise ValueError('invalid_request')
    return value


class APIMart:
    def __init__(self, store, client=None, *, network=None, sleep_fn=None,
                 image_mcp_url=None, image_mcp_token=None, image_mcp_client=None,
                 allow_local_submit_fallback=False):
        self.accepting = True
        self.allow_local_submit_fallback = bool(allow_local_submit_fallback)
        self.accounts = Accounts(store)
        self.calls = Calls(store)
        self.client = client or httpx.Client(follow_redirects=False, timeout=15, trust_env=False)
        self.network = network
        self.execution = Execution(self.calls, self.client, transport=self.transport, sleep_fn=sleep_fn)
        self.image_mcp = ImageMCPClient(
            self.calls,
            url=image_mcp_url,
            token=image_mcp_token,
            client=image_mcp_client,
        )
        self.bg_executor = ThreadPoolExecutor(max_workers=24, thread_name_prefix='apimart-studio')
        self.bg_tasks: set[asyncio.Task] = set()

    def prepare_studio_submit(self, organization: str, actor: str, raw: dict, header_idem: str = ''):
        if not self.accepting:
            raise APIError('channel_unavailable', 503)
        allowed_top = {
            'operation_id', 'project_id', 'account_id', 'model_id', 'action', 'mode',
            'prompt', 'params', 'inputs',
        }
        if not isinstance(raw, dict) or set(raw) - allowed_top:
            raise APIError('invalid_request', 400)
        operation_id = raw.get('operation_id') or header_idem
        if not isinstance(operation_id, str) or not IDENTITY.fullmatch(operation_id):
            raise APIError('invalid_identity', 400)
        if header_idem and header_idem != operation_id:
            raise APIError('idempotency_key_mismatch', 400)
        raw_account = raw.get('account_id')
        if raw_account in (None, '', 'default'):
            account_id = None
        else:
            try:
                account_id = str(uuid.UUID(str(raw_account)))
            except (ValueError, TypeError):
                raise APIError('invalid_account_request', 400) from None
        action = raw.get('action') if raw.get('action') is not None else raw.get('mode', 'generate')
        if action not in {'generate', 'edit'}:
            raise APIError('unsupported_parameter', 400)
        model_id = raw.get('model_id') or 'midjourney-v8.2'
        if not isinstance(model_id, str) or model_id not in self.execution.models:
            raise APIError('capability_not_supported', 400)
        if action == 'edit' and model_id == 'midjourney-v9':
            raise APIError('capability_not_supported', 400)
        inputs = raw.get('inputs', [])
        if not isinstance(inputs, list) or len(inputs) > 4:
            raise APIError('invalid_references', 400)
        if action == 'edit' and not (1 <= len(inputs) <= 4):
            raise APIError('invalid_references', 400)
        resolved_images = []
        for item in inputs:
            if not isinstance(item, dict):
                raise APIError('invalid_references', 400)
            if set(item) == {'input_id'}:
                parsed = self.calls.resolve_staged_input(organization, item['input_id'])
                resolved_images.append({'mime_type': parsed['mime_type'], 'data': parsed['data']})
            elif ('source_call_id' in item or 'artifact_id' in item) and set(item) <= {'source_call_id', 'artifact_id', 'output_idx'}:
                ref_ident = item.get('source_call_id') or item.get('artifact_id')
                out_idx = item.get('output_idx', 0)
                if type(out_idx) is not int or not 0 <= out_idx < 4:
                    raise APIError('invalid_references', 400)
                resolved_images.append(self.execution.resolve_source_call_image(organization, ref_ident, output_idx=out_idx))
            elif set(item) == {'data_url'}:
                parsed = parse_data_url(item['data_url'], source=True)
                resolved_images.append({'mime_type': parsed['mime_type'], 'data': parsed['data']})
            else:
                raise APIError('invalid_references', 400)
        params = raw.get('params') if raw.get('params') is not None else {}
        if not isinstance(params, dict):
            raise APIError('invalid_payload', 400)
        allowed_params = {
            'project_id', 'aspect_ratio', 'speed', 'raw', 'hd', 'thinking',
            'stylize', 'weird', 'chaos', 'seed', 'sref', 'sw', 'iw',
            'negative_prompt', 'personalize',
            'upscale', 'upscale_index',
        }
        if set(params) - allowed_params:
            raise APIError('unsupported_parameter', 400)
        exec_payload = {
            'prompt': raw.get('prompt'),
            'action': action,
            'images': resolved_images,
        }
        int_fields = {'stylize', 'weird', 'chaos', 'seed', 'sw', 'upscale_index'}
        for key, val in params.items():
            if key == 'project_id' or val is None or val == '':
                continue
            if key == 'sw' and not params.get('sref') and '--sref' not in str(raw.get('prompt') or ''):
                continue
            if key in int_fields and isinstance(val, str):
                stripped = val.strip()
                if not stripped:
                    continue
                if stripped.lstrip('-').isdigit():
                    val = int(stripped)
                else:
                    raise APIError('unsupported_parameter', 400)
            exec_payload[key] = val
        task_id = f'imgtask-{uuid.uuid4().hex[:12]}'
        caller_id = f'studio:{actor}'
        return self.execution.prepare(
            organization, caller_id, operation_id, task_id, model_id,
            exec_payload, account_id,
            source='studio_ui', initial_state='queued',
        )

    @staticmethod
    def validate_cleanup_items(raw: dict) -> list[dict]:
        if not isinstance(raw, dict) or set(raw) != {'items'}:
            raise APIError('invalid_cleanup_request', 400)
        items = raw.get('items')
        if not isinstance(items, list) or not (1 <= len(items) <= 200):
            raise APIError('invalid_cleanup_request', 400)
        seen_keys: set[str] = set()
        normalized: list[dict] = []
        for item in items:
            if not isinstance(item, dict) or set(item) - {'task_id', 'call_id', 'kind'}:
                raise APIError('invalid_cleanup_request', 400)
            kind = item.get('kind')
            if kind not in {'review', 'failed'}:
                raise APIError('invalid_cleanup_request', 400)
            raw_call = item.get('call_id')
            raw_task = item.get('task_id')
            call_id = None
            task_id = None
            if raw_call is not None:
                if not isinstance(raw_call, str) or not (1 <= len(raw_call.strip()) <= 256):
                    raise APIError('invalid_cleanup_request', 400)
                call_id = raw_call.strip()
            if raw_task is not None:
                if not isinstance(raw_task, str) or not (1 <= len(raw_task.strip()) <= 256):
                    raise APIError('invalid_cleanup_request', 400)
                task_id = raw_task.strip()
            if not call_id and not task_id:
                raise APIError('invalid_cleanup_request', 400)
            dedup_key = f'call:{call_id}' if call_id else f'task:{task_id}'
            if dedup_key in seen_keys:
                raise APIError('invalid_cleanup_request', 400)
            seen_keys.add(dedup_key)
            normalized.append({'call_id': call_id, 'task_id': task_id, 'kind': kind})
        return normalized

    def validate_proxy(self, organization, value):
        value = proxy_reference(value)
        if value['mode'] == 'proxy':
            if self.network is None:
                raise ProxyUnavailable()
            return self.network.resolve_url(organization, value)
        return None

    @contextmanager
    def transport(self, organization, value):
        url = self.validate_proxy(organization, value)
        if url is None:
            yield self.client
            return
        try:
            client = httpx.Client(proxy=url, trust_env=False, follow_redirects=False, timeout=15)
        except (ValueError, ImportError):
            raise ProxyUnavailable() from None
        with client:
            yield client

    def check(self, account, key, organization=None):
        return self.observe(account, key, organization)[0]

    def observe(self, account, key, organization=None):
        base = origin(account['api_url'])
        headers = {'Authorization': 'Bearer ' + key}
        try:
            with self.transport(organization, account['proxy']) as client:
                with client.stream('GET', base + '/balance', headers=headers, timeout=15, follow_redirects=False) as result:
                    if result.status_code in {401, 403}:
                        return 'invalid', None
                    if result.status_code == 200:
                        data = bytearray()
                        for chunk in result.iter_bytes():
                            data.extend(chunk)
                            if len(data) > 1024 * 1024:
                                return 'unavailable', None
                        try:
                            return 'active', usage(json.loads(data))
                        except (ValueError, TypeError):
                            return 'active', None
                    if result.status_code not in {404, 405}:
                        return 'unavailable', None
                with client.stream('GET', base + '/models', headers=headers, timeout=15, follow_redirects=False) as fallback:
                    if fallback.status_code in {401, 403}:
                        return 'invalid', None
                    if fallback.status_code == 200:
                        return 'active', None
                    return 'unavailable', None
        except ProxyUnavailable:
            raise
        except (httpx.HTTPError, ValueError, TypeError):
            return 'unavailable', None


def create_app(service=None, token=None):
    service = service or APIMart(Store(os.environ.get('APIMART_STATE_DB', '/data/apimart/state.sqlite3'),
                                       os.environ['APIMART_ENCRYPTION_KEY']))
    accounts = service.accounts
    token = token if token is not None else os.environ.get('APIMART_MANAGEMENT_TOKEN', '')
    refreshes = {}
    dashboard = Path(os.environ.get('APIMART_DASHBOARD_DIR', '/app/dashboard'))
    assets = DashboardAssets(dashboard) if dashboard.is_dir() else None

    async def refresh(org, actor, account_id):
        account = accounts.get(org, account_id)
        revision, key = accounts.credential(org, account_id)
        if account['revision'] != revision:
            raise Conflict('revision_conflict')
        state, observation = await run_in_threadpool(service.observe, account, key, org)
        return {'schema_version': 1, 'account': accounts.checked(org, actor, account_id, revision, state, observation=observation),
                'authorization_state': state, 'balance_status': 'observed' if observation else 'unavailable'}

    def finished(identity, task):
        if refreshes.get(identity) is task:
            refreshes.pop(identity)
        if not task.cancelled():
            task.exception()

    async def manage(request):
        try:
            authorization = request.headers.getlist('authorization')
            if len(token) < 32 or len(authorization) != 1 or not hmac.compare_digest(authorization[0], 'Bearer ' + token):
                raise APIError('unauthorized', 401)
            path = request.url.path
            if path == '/v1/activity':
                with accounts.store.connect() as db:
                    rows = db.execute('SELECT state,COUNT(*) FROM channel_calls GROUP BY state').fetchall()
                terminal = {'completed', 'failed', 'rejected'}
                active = {'acceptance_unknown', 'queued', 'in_queue', 'in_progress'}
                if any(state not in terminal | active for state, _ in rows):
                    raise APIError('activity_unavailable', 503)
                return response({'schema_version': 1, 'scope': 'installation',
                    'submitted_count': sum(count for _, count in rows),
                    'active_count': sum(count for state, count in rows if state in active)})
            if path.startswith('/internal/'):
                if assets is None:
                    raise APIError('dashboard_unavailable', 503)
                if path == '/internal/dashboard-declaration':
                    data, mime = assets.declaration, 'application/json'
                elif path == '/internal/dashboard-index':
                    data, mime = assets.index, 'application/json'
                else:
                    try:
                        data, mime = assets.asset(request.path_params['asset'])
                    except (KeyError, ValueError, OSError):
                        raise APIError('dashboard_asset_unavailable', 404) from None
                return Response(data, headers={'Content-Type': mime, 'Cache-Control': 'no-store',
                                               'X-Content-Type-Options': 'nosniff'})
            org, actor = request.headers.get('x-organization-id', ''), request.headers.get('x-user-id', '')
            if not IDENTITY.fullmatch(org) or not IDENTITY.fullmatch(actor):
                raise APIError('forbidden', 403)
            if path == '/v1/proxies':
                return response(await run_in_threadpool(service.network.list, org) if service.network else
                                {'schema_version': 1, 'items': []})
            if path in {'/v1/calls', '/v1/calls/search'}:
                query = await body(request) if request.method == 'POST' else dict(request.query_params)
                allowed_filters = {
                    'account_id', 'state', 'search', 'limit', 'offset',
                    'media', 'created_from', 'created_before',
                    'model_id', 'operation', 'source', 'exclude_hidden', 'ssot_works',
                }
                if set(query) - allowed_filters:
                    raise ValueError('invalid_filter')
                for key, value in query.items():
                    if key in {'limit', 'offset'}:
                        if request.method == 'GET' and isinstance(value, str) and value.isascii() and value.isdigit():
                            query[key] = int(value)
                        if type(query[key]) is not int:
                            raise ValueError('invalid_pagination')
                    elif key in {'exclude_hidden', 'ssot_works'}:
                        if request.method == 'GET' and isinstance(value, str):
                            low_val = value.strip().lower()
                            if low_val in {'true', '1'}:
                                query[key] = True
                            elif low_val in {'false', '0'}:
                                query[key] = False
                            else:
                                raise ValueError('invalid_filter')
                        if type(query[key]) is not bool:
                            raise ValueError('invalid_filter')
                    elif not isinstance(value, str) or len(value) > 200:
                        raise ValueError('invalid_filter')
                if 'account_id' in query:
                    query['account'] = query.pop('account_id')
                is_ssot_works = bool(query.get('exclude_hidden') or query.get('ssot_works'))
                query.pop('ssot_works', None)
                if is_ssot_works and service.image_mcp.enabled:
                    fwd = extract_identity_headers(request.headers)
                    return response(await run_in_threadpool(service.image_mcp.search_works, org, fwd, **query))
                return response(await run_in_threadpool(service.calls.list, org, **query))
            if path == '/v1/calls/inputs':
                value = await body(request, limit=4 * 1024 * 1024)
                if (set(value) - {'data_url', 'filename', 'project_id'}
                        or not isinstance(value.get('data_url'), str)
                        or (value.get('filename') is not None and not isinstance(value.get('filename'), str))
                        or (value.get('project_id') is not None and not isinstance(value.get('project_id'), str))):
                    raise APIError('invalid_image', 400)
                if service.image_mcp.enabled:
                    fwd = extract_identity_headers(request.headers)
                    uploaded = await run_in_threadpool(
                        service.image_mcp.upload_input,
                        fwd,
                        data_url=value['data_url'],
                        filename=value.get('filename'),
                        project_id=value.get('project_id'),
                    )
                    return response(uploaded)
                try:
                    staged = await run_in_threadpool(service.calls.stage_input, org, value['data_url'])
                except ValueError as err:
                    code = str(err) if re.fullmatch(r'[a-z][a-z0-9_]{0,63}', str(err)) else 'invalid_image'
                    raise APIError(code, 400) from None
                return response(staged)
            if path == '/v1/calls/media':
                value = await body(request)
                if set(value) - {'artifact_id', 'call_id', 'task_id', 'kind', 'idx', 'index', 'thumb'}:
                    raise APIError('invalid_request', 400)
                raw_aid = value.get('artifact_id')
                raw_cid = value.get('call_id')
                raw_tid = value.get('task_id')
                if ((raw_aid is not None and not isinstance(raw_aid, str))
                        or (raw_cid is not None and not isinstance(raw_cid, str))
                        or (raw_tid is not None and not isinstance(raw_tid, str))):
                    raise APIError('invalid_request', 400)
                aid = (raw_aid or '').strip()
                tid = (raw_tid or raw_cid or '').strip()
                if not aid and not tid:
                    raise APIError('invalid_request', 400)
                kind = value.get('kind', 'output')
                idx = value.get('index', value.get('idx', 0))
                thumb = value.get('thumb', False)
                if type(thumb) is not bool:
                    raise APIError('invalid_request', 400)
                if service.image_mcp.enabled:
                    fwd = extract_identity_headers(request.headers)
                    media_doc = await run_in_threadpool(
                        service.image_mcp.fetch_media,
                        fwd,
                        artifact_id=aid or None,
                        task_id=tid or None,
                        kind=kind,
                        index=idx,
                        thumb=thumb,
                    )
                    return response(media_doc)
                try:
                    media_doc = await run_in_threadpool(
                        service.execution.media, org, raw_cid or tid or aid, kind=kind, idx=idx, thumb=thumb,
                    )
                except KeyError as err:
                    code = str(err.args[0]) if err.args and re.fullmatch(r'[a-z][a-z0-9_]{0,63}', str(err.args[0])) else 'call_not_found'
                    raise APIError(code, 404) from None
                except ValueError as err:
                    code = str(err) if re.fullmatch(r'[a-z][a-z0-9_]{0,63}', str(err)) else 'invalid_request'
                    raise APIError(code, 400) from None
                return response(media_doc)
            if path == '/v1/calls/cleanup':
                try:
                    value = await body(request, limit=65536)
                except (ValueError, TypeError):
                    raise APIError('invalid_cleanup_request', 400) from None
                items = service.validate_cleanup_items(value)
                if service.image_mcp.enabled:
                    fwd = extract_identity_headers(request.headers)
                    cleaned = await run_in_threadpool(service.image_mcp.cleanup_works, fwd, items)
                    return response(cleaned)
                cleaned = await run_in_threadpool(service.execution.cleanup_calls, org, items)
                return response(cleaned)
            if path == '/v1/calls/submit':
                value = await body(request, limit=4 * 1024 * 1024)
                if rejection := obsolete_limit(value):
                    return rejection
                if service.image_mcp.enabled:
                    if not service.accepting:
                        raise APIError('channel_unavailable', 503)
                    fwd = extract_identity_headers(request.headers)
                    sub_doc, sub_status = await run_in_threadpool(
                        service.image_mcp.submit_work,
                        fwd,
                        value,
                        header_idem=request.headers.get('idempotency-key', ''),
                        allowed_models=service.execution.models,
                    )
                    return response(sub_doc, sub_status)
                if not service.allow_local_submit_fallback:
                    raise APIError('image_mcp_required', 503)
                try:
                    row, fresh, norm_value, resolved_model = await run_in_threadpool(
                        service.prepare_studio_submit, org, actor, value,
                        request.headers.get('idempotency-key', ''),
                    )
                except KeyError as err:
                    code = str(err.args[0]) if err.args and re.fullmatch(r'[a-z][a-z0-9_]{0,63}', str(err.args[0])) else 'input_not_found'
                    raise APIError(code, 404) from None
                except ValueError as err:
                    code = str(err) if re.fullmatch(r'[a-z][a-z0-9_]{0,63}', str(err)) else 'invalid_request'
                    raise APIError(code, 400) from None
                if fresh:
                    service.execution.mark_active(row['id'])
                    try:
                        future = service.bg_executor.submit(
                            service.execution.execute_reserved,
                            org, row, norm_value, resolved_model,
                            async_mode=True,
                        )
                    except Exception:
                        service.execution.unmark_active(row['id'])
                        raise
                    future.add_done_callback(lambda _fut, cid=row['id']: service.execution.unmark_active(cid))

                    async def _track_bg(fut):
                        try:
                            await asyncio.shield(asyncio.wrap_future(fut))
                        except asyncio.CancelledError:
                            pass

                    bg_task = asyncio.create_task(_track_bg(future))
                    service.bg_tasks.add(bg_task)
                    bg_task.add_done_callback(service.bg_tasks.discard)
                status_code = 202 if row['state'] in {'queued', 'in_queue', 'in_progress', 'acceptance_unknown'} else 200
                return response({
                    'schema_version': 1,
                    'call_id': row['id'],
                    'task_id': row['task_id'],
                    'state': row['state'],
                }, status_code)
            if path == '/v1/accounts/search' or (path == '/v1/accounts' and request.method == 'GET'):
                query = await body(request) if request.method == 'POST' else dict(request.query_params)
                if set(query) - {'search', 'status', 'limit', 'offset'}:
                    raise ValueError('invalid_filter')
                for key, value in query.items():
                    if key in {'limit', 'offset'}:
                        if request.method == 'GET' and isinstance(value, str) and value.isascii() and value.isdigit():
                            query[key] = int(value)
                        if type(query[key]) is not int:
                            raise ValueError('invalid_pagination')
                    elif not isinstance(value, str) or len(value) > 200:
                        raise ValueError('invalid_filter')
                payload = accounts.list(org, **query)
                payload['image_mcp_ssot'] = bool(service.image_mcp.enabled)
                return response(payload)
            if path == '/v1/accounts':
                value = await body(request)
                value['proxy'] = requested_proxy(value.get('proxy'))
                operation = value.pop('operation_id', request.headers.get('idempotency-key', ''))
                if request.headers.get('idempotency-key', operation) != operation:
                    raise ValueError('idempotency_key_mismatch')
                return response(await run_in_threadpool(accounts.create, org, actor, operation, value,
                    validate_proxy=lambda proxy: service.validate_proxy(org, proxy)), 201)
            account_id = str(request.path_params['account_id'])
            if path.endswith('/refresh'):
                identity = (org, account_id)
                task = refreshes.get(identity)
                if task is None:
                    task = asyncio.create_task(refresh(org, actor, account_id))
                    refreshes[identity] = task
                    task.add_done_callback(lambda task, identity=identity: finished(identity, task))
                return response(await asyncio.shield(task))
            if path.endswith('/credential'):
                value = await body(request)
                if set(value) - {'api_key', 'expected_revision', 'api_url', 'proxy'} or 'expected_revision' not in value:
                    raise ValueError('invalid_credential_request')
                key, revision = value.get('api_key'), value['expected_revision']
                if key is not None and (not isinstance(key, str) or not 16 <= len(key) <= 4096 or any(c.isspace() for c in key)):
                    raise ValueError('invalid_key')
                if type(revision) is not int or revision < 1:
                    raise ValueError('invalid_revision')
                account = accounts.get(org, account_id)
                if account['revision'] != revision:
                    raise Conflict('revision_conflict')
                if account['status'] == 'archived':
                    raise Conflict('account_archived')
                if key is None:
                    current_revision, key = accounts.credential(org, account_id)
                    if current_revision != revision:
                        raise Conflict('revision_conflict')
                connection = {'api_url': origin(value.get('api_url', account['api_url'])),
                              'proxy': requested_proxy(value.get('proxy', account['proxy']))}
                candidate = {**account, **connection}
                state = await run_in_threadpool(service.check, candidate, key, org)
                updated = accounts.checked(org, actor, account_id, revision, state, key, connection)
                return response({'schema_version': 1, 'account': updated, 'authorization_state': state},
                                200 if state == 'active' else 422 if state == 'invalid' else 503)
            if request.method == 'GET':
                return response(accounts.get(org, account_id))
            value = await body(request)
            revision = value.pop('expected_revision', None)
            return response(accounts.patch(org, actor, account_id, revision, value, archive=request.method == 'DELETE'))
        except ProxyUnavailable:
            return response({'error': 'proxy_unavailable'}, 503)
        except ImageMCPError as error:
            return response({'error': error.code}, error.status)
        except APIError as error:
            return response({'error': error.code}, error.status)
        except Conflict as error:
            return response({'error': str(error)}, 409)
        except KeyError:
            return response({'error': 'account_not_found'}, 404)
        except (ValueError, TypeError):
            return response({'error': 'invalid_account_request'}, 400)

    async def health(request):
        return response({'service': 'apimart-channel', 'version': __version__, 'status': 'ok',
                         'management': True, 'execution_capabilities': ['image']})

    return Starlette(routes=[Route('/health', health), Route('/v1/proxies', manage), Route('/v1/activity', manage),
        Route('/internal/dashboard-declaration', manage), Route('/internal/dashboard-index', manage),
        Route('/internal/dashboard/{asset:path}', manage),
        Route('/v1/calls', manage), Route('/v1/calls/search', manage, methods=['POST']),
        Route('/v1/calls/inputs', manage, methods=['POST']),
        Route('/v1/calls/media', manage, methods=['POST']),
        Route('/v1/calls/submit', manage, methods=['POST']),
        Route('/v1/calls/cleanup', manage, methods=['POST']),
        Route('/v1/accounts', manage, methods=['GET', 'POST']),
        Route('/v1/accounts/search', manage, methods=['POST']),
        Route('/v1/accounts/{account_id:uuid}', manage, methods=['GET', 'PATCH', 'DELETE']),
        Route('/v1/accounts/{account_id:uuid}/refresh', manage, methods=['POST']),
        Route('/v1/accounts/{account_id:uuid}/credential', manage, methods=['PUT'])])


def obsolete_limit(value):
    if not isinstance(value, dict):
        raise APIError("invalid_request", 400)
    for part in (value, value.get("params"), value.get("parameters"), value.get("payload")):
        if isinstance(part, dict):
            for key in ("budget_limit", "price_ceiling", "budget_unit", "budget_per_call",
                        "total_budget", "points", "platform_points"):
                if key in part:
                    return response({"error": "unsupported_parameter", "field": key,
                                     "message": "Update the client before submitting.",
                                     "accepted": False, "state": "rejected", "schema_version": 1}, 422)


def create_execution(service, token, *, video_env=None):
    from .video import Video, identity, directory
    env = os.environ if video_env is None else video_env
    video_token = env.get('APIMART_VIDEO_EXECUTION_TOKEN', '')
    video = None
    if video_token:
        if len(video_token) < 32 or video_token in (token, env.get('APIMART_MANAGEMENT_TOKEN')):
            raise ValueError('independent_video_token_required')
        video = Video(service, env)

    async def dispatch_video(request):
        if request.url.query or request.headers.getlist('x-caller-id') != ['video-mcp']:
            raise APIError('forbidden', 403)
        if request.url.path == '/v1/capabilities':
            return response(directory(video.enabled))
        def scoped(key):
            values = request.headers.getlist(key)
            if len(values) != 1 or not IDENTITY.fullmatch(values[0]):
                raise APIError('invalid_identity', 403)
            return values[0]
        org, project = scoped('x-organization-id'), scoped('x-project-id')
        if request.url.path in ('/v1/calls', '/v1/calls/preflight'):
            if not service.accepting:
                raise APIError('unavailable', 503)
            value = await body(request, limit=512 * 1024)
            if rejection := obsolete_limit(value):
                return rejection
            return response(await run_in_threadpool(video.submit, org, project, value,
                                                    request.url.path.endswith('/preflight')))
        if 'operation_id' in request.path_params:
            op = identity(request.path_params['operation_id'])
            row = await run_in_threadpool(service.calls.by_operation, org, 'video-mcp', op)
            return response(await run_in_threadpool(video.snapshot, org, project, row['call_id']))
        if 'call_id' not in request.path_params:
            raise APIError('forbidden', 403)
        call = str(request.path_params['call_id'])
        if request.url.path.endswith('/result'):
            return await run_in_threadpool(video.original, org, project, call)
        if request.url.path.endswith('/recover'):
            return response(await run_in_threadpool(video.recover, org, project, call, await body(request)))
        if request.url.path.endswith('/artifact-receipt'):
            return response(await run_in_threadpool(video.acknowledge, org, project, call, await body(request)))
        return response(await run_in_threadpool(video.poll, org, project, call))

    async def execute(request):
        try:
            authorization = request.headers.getlist('authorization')
            if video and len(authorization) == 1 and hmac.compare_digest(authorization[0], 'Bearer ' + video_token):
                return await dispatch_video(request)
            if len(token) < 32 or len(authorization) != 1 or not hmac.compare_digest(authorization[0], 'Bearer ' + token):
                raise APIError('unauthorized', 401)
            if request.url.path.endswith(('/artifact-receipt', '/recover', '/preflight')) or len(request.headers.getlist('x-caller-id')) != 1:
                raise APIError('forbidden', 403)
            if request.url.path == '/v1/capabilities' and request.method == 'GET':
                caller = request.headers.get('x-caller-id', '')
                if caller != 'image-mcp':
                    raise APIError('forbidden', 403)
                return response(capabilities_document(service.execution.models))
            if request.url.query or len(request.headers.getlist('x-organization-id')) != 1 or len(request.headers.getlist('x-caller-id')) != 1:
                raise APIError('invalid_identity', 403)
            org = request.headers.get('x-organization-id', '')
            caller = request.headers.get('x-caller-id', '')
            if not IDENTITY.fullmatch(org) or caller != 'image-mcp':
                raise APIError('forbidden', 403)
            if request.method == 'POST':
                if request.url.path == '/v1/budget':
                    value = await body(request, limit=4096)
                    if rejection := obsolete_limit(value):
                        return rejection
                    if set(value) - {'model_id', 'speed', 'count', 'action'}:
                        raise ValueError('invalid_request')
                    model, speed = value.get('model_id'), value.get('speed', 'fast')
                    count, action = value.get('count', 1), value.get('action', 'generate')
                    if (model not in service.execution.models or speed not in ESTIMATED_COST_USD
                            or type(count) is not int or not 1 <= count <= 12
                            or action not in ('generate', 'edit')
                            or (action == 'edit' and model == 'midjourney-v9')):
                        raise ValueError('invalid_request')
                    return response({'unit': 'USD', 'amount': str(ESTIMATED_COST_USD[speed] * count),
                                     'speed': speed, 'count': count})
                if request.url.path == '/v1/calls/cleanup-unknown':
                    value = await body(request)
                    if set(value) - {'operation_ids'}:
                        raise ValueError('invalid_request')
                    op_ids = value.get('operation_ids')
                    if op_ids is not None:
                        if not isinstance(op_ids, list) or len(op_ids) > 1000 or any(not isinstance(item, str) or not IDENTITY.fullmatch(item) for item in op_ids):
                            raise ValueError('invalid_identity')
                    return response(await run_in_threadpool(service.calls.cleanup_unknown, org, caller, op_ids))
                if not service.accepting:
                    return response({'error': 'channel_unavailable', 'schema_version': 1,
                                     'accepted': False, 'state': 'rejected'}, 503)
                value = await body(request, 64 * 1024 * 1024)
                if rejection := obsolete_limit(value):
                    return rejection
                if set(value) - {'idempotency_key', 'task_id', 'model_id', 'capability', 'payload', 'account_id'}:
                    raise ValueError('invalid_request')
                if value.get('capability') != 'image':
                    raise APIError('capability_not_supported')
                for field in ('idempotency_key', 'task_id'):
                    if not isinstance(value.get(field), str) or not IDENTITY.fullmatch(value[field]):
                        raise ValueError('invalid_identity')
                account = value.get('account_id')
                if account is not None:
                    account = str(uuid.UUID(account))
                return response(await run_in_threadpool(service.execution.submit, org, caller,
                    value['idempotency_key'], value['task_id'], value.get('model_id'), value.get('payload'),
                    account))
            if 'operation_id' in request.path_params:
                return response(service.calls.by_operation(org, caller, request.path_params['operation_id']))
            call_id = str(request.path_params['call_id'])
            if request.url.path.endswith('/result'):
                return response(service.execution.result(org, caller, call_id))
            return response(service.calls.project(service.calls.get(org, call_id, caller)))
        except APIError as error:
            return response({'error': error.code}, error.status)
        except Conflict as error:
            return response({'error': str(error)}, 409)
        except KeyError:
            return response({'error': 'call_not_found'}, 404)
        except (ValueError, TypeError, AttributeError):
            return response({'error': 'invalid_request'}, 400)

    return Starlette(routes=[
        Route('/v1/budget', execute, methods=['POST']),
        Route('/v1/capabilities', execute, methods=['GET']),
        Route('/v1/calls', execute, methods=['POST']),
        Route('/v1/calls/cleanup-unknown', execute, methods=['POST']),
        Route('/v1/calls/by-idempotency/{operation_id}', execute),
        Route('/v1/calls/{call_id:uuid}', execute),
        Route('/v1/calls/{call_id:uuid}/result', execute),
        Route('/v1/calls/preflight', execute, methods=['POST']),
        Route('/v1/calls/{call_id:uuid}/recover', execute, methods=['POST']),
        Route('/v1/calls/{call_id:uuid}/artifact-receipt', execute, methods=['POST']),
    ])


async def main():
    path = os.environ.get('APIMART_STATE_DB', '/data/apimart/state.sqlite3')
    with execution_owner(path):
        network = NetworkProxies(os.environ['APIMART_NETWORK_URL'], os.environ.get('APIMART_NETWORK_TOKEN', '')) if os.environ.get('APIMART_NETWORK_URL') else None
        service = APIMart(Store(path, os.environ['APIMART_ENCRYPTION_KEY']), network=network)
        management_token = os.environ.get('APIMART_MANAGEMENT_TOKEN', '')
        execution_token = os.environ.get('APIMART_EXECUTION_TOKEN', '')
        if min(len(management_token), len(execution_token)) < 32 or hmac.compare_digest(management_token, execution_token):
            raise ValueError('independent_listener_tokens_required')
        apps = [(create_app(service, management_token), 8000), (create_execution(service, execution_token), 8001)]
        publisher = configured_publisher(os.environ, service.accounts.store, __version__)
        lifetime = None

        class ChannelServer(uvicorn.Server):
            def handle_exit(self, sig, frame):
                service.accepting = False
                if lifetime:
                    lifetime.begin_draining()
                super().handle_exit(sig, frame)
                for server in servers:
                    server.should_exit = True
                    server.force_exit = self.force_exit

        servers = [ChannelServer(uvicorn.Config(app, host='0.0.0.0', port=port, access_log=False)) for app, port in apps]
        publication_task = None
        if publisher:
            lifetime = PublicationLifetime(publisher, servers, lambda value: setattr(service, 'accepting', value))
            publication_task = asyncio.create_task(lifetime.run())
        try:
            def begin_draining():
                service.accepting = False
                if lifetime:
                    lifetime.begin_draining()
            await serve_owned_servers(servers, begin_draining)
        finally:
            try:
                if lifetime:
                    await lifetime.finish(publication_task)
            finally:
                service.client.close()
                service.image_mcp.close()
                if network:
                    network.close()


if __name__ == '__main__':
    asyncio.run(main())
