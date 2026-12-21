"""Durable account-bound calls and shared USD reservations."""
from __future__ import annotations

import hashlib
import json
import uuid
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta, UTC
from urllib.parse import urlsplit

from .accounts import Accounts
from .image import make_webp_thumb, parse_data_url
from .store import Conflict, now

SAFE_PARAM_KEYS = (
    'aspect_ratio', 'speed', 'raw', 'hd', 'thinking',
    'stylize', 'weird', 'chaos', 'seed', 'sref', 'sw', 'iw',
    'negative_prompt', 'personalize', 'upscale', 'upscale_index',
)


def _sanitize_sref_value(value):
    def clean_token(tok: str) -> str | None:
        tok = tok.strip()
        if not tok:
            return None
        parsed = urlsplit(tok)
        if parsed.scheme in ('http', 'https') and parsed.hostname:
            port = f':{parsed.port}' if parsed.port else ''
            return f'{parsed.scheme}://{parsed.hostname}{port}{parsed.path}'
        return tok

    if isinstance(value, list):
        cleaned = [c for item in value if isinstance(item, str) and (c := clean_token(item))]
        return cleaned or None
    if isinstance(value, str):
        cleaned = [c for item in value.split() if (c := clean_token(item))]
        return ' '.join(cleaned) if cleaned else None
    return None


def sanitize_params_for_storage(payload_dict: dict | None) -> dict:
    if not isinstance(payload_dict, dict):
        return {}
    out = {}
    for key in SAFE_PARAM_KEYS:
        val = payload_dict.get(key)
        if val is None or val == '':
            continue
        if key == 'sref':
            cleaned = _sanitize_sref_value(val)
            if cleaned is not None:
                out[key] = cleaned
        else:
            out[key] = val
    return out


def amount(value):
    if not isinstance(value, str) or not 1 <= len(value) <= 32:
        raise ValueError('invalid_amount')
    try:
        number = Decimal(value)
        if not number.is_finite() or number < 0 or number > Decimal('1e15') or number.as_tuple().exponent < -8:
            raise ValueError('invalid_amount')
    except InvalidOperation:
        raise ValueError('invalid_amount') from None
    return '0' if number == 0 else format(number, 'f')


class Calls:
    def __init__(self, store):
        self.store = store
        Accounts(store)
        with store.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS channel_calls (
                  id TEXT PRIMARY KEY, organization_id TEXT NOT NULL,
                  caller_id TEXT NOT NULL, operation_id TEXT NOT NULL, digest TEXT NOT NULL,
                  task_id TEXT NOT NULL, account_id TEXT NOT NULL, credential_version INTEGER NOT NULL,
                  quota_subject_id TEXT NOT NULL, model_id TEXT NOT NULL,
                  provider_request_id TEXT, state TEXT NOT NULL, accepted INTEGER,
                  budget_amount TEXT, reservation_amount TEXT NOT NULL, settlement_amount TEXT,
                  settlement_source TEXT NOT NULL DEFAULT 'unknown',
                  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
                  revision INTEGER NOT NULL DEFAULT 1,
                  UNIQUE(organization_id, caller_id, operation_id)
                );
                CREATE INDEX IF NOT EXISTS channel_calls_quota
                  ON channel_calls(organization_id, quota_subject_id);
            ''')
            columns = {row['name'] for row in db.execute('PRAGMA table_info(channel_calls)')}
            if 'action' not in columns:
                db.execute("ALTER TABLE channel_calls ADD COLUMN action TEXT NOT NULL DEFAULT 'generate'")
            if 'finished_at' not in columns:
                db.execute('ALTER TABLE channel_calls ADD COLUMN finished_at TEXT')
            if 'reservation_unknown' not in columns:
                db.execute('ALTER TABLE channel_calls ADD COLUMN reservation_unknown INTEGER NOT NULL DEFAULT 0')
            if 'api_url' not in columns:
                db.execute('ALTER TABLE channel_calls ADD COLUMN api_url TEXT')
            if 'proxy_json' not in columns:
                db.execute('ALTER TABLE channel_calls ADD COLUMN proxy_json TEXT')
            if 'concurrent_limit' not in columns:
                db.execute('ALTER TABLE channel_calls ADD COLUMN concurrent_limit INTEGER NOT NULL DEFAULT 4')
            if 'reason_code' not in columns:
                db.execute('ALTER TABLE channel_calls ADD COLUMN reason_code TEXT')
            if 'error_json' not in columns:
                db.execute('ALTER TABLE channel_calls ADD COLUMN error_json TEXT')
            for name, kind in [('diagnostic_code', 'TEXT'), ('diagnostic_stage', 'TEXT'),
                               ('upstream_status', 'INTEGER'), ('prompt', 'TEXT'),
                               ('params_json', 'TEXT'), ('thumb_data_url', 'TEXT'),
                               ('input_thumbs_json', 'TEXT')]:
                if name not in columns:
                    db.execute(f'ALTER TABLE channel_calls ADD COLUMN {name} {kind}')
            if 'source' not in columns:
                db.execute("ALTER TABLE channel_calls ADD COLUMN source TEXT NOT NULL DEFAULT 'mcp'")
            if 'gallery_hidden' not in columns:
                db.execute('ALTER TABLE channel_calls ADD COLUMN gallery_hidden INTEGER NOT NULL DEFAULT 0')
            if 'output_count' not in columns:
                db.execute('ALTER TABLE channel_calls ADD COLUMN output_count INTEGER NOT NULL DEFAULT 1')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS channel_staged_inputs (
                  input_id TEXT PRIMARY KEY,
                  organization_id TEXT NOT NULL,
                  data_ciphertext BLOB NOT NULL,
                  thumb_data_url TEXT NOT NULL,
                  created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS channel_staged_inputs_org_created
                  ON channel_staged_inputs(organization_id, created_at);
            ''')

    @staticmethod
    def cleanup_kind(row, *, now_dt: datetime | None = None) -> str:
        if bool(row.get('gallery_hidden')):
            return ''
        state = row.get('state')
        if state in ('failed', 'rejected'):
            return 'failed'
        if state == 'acceptance_unknown':
            return 'review'
        if state in ('queued', 'in_queue', 'in_progress'):
            raw_created = row.get('created_at')
            if isinstance(raw_created, str) and raw_created:
                try:
                    created_dt = datetime.fromisoformat(raw_created)
                    if created_dt.tzinfo is None:
                        created_dt = created_dt.replace(tzinfo=UTC)
                    ref_now = now_dt or datetime.now(UTC)
                    if (ref_now - created_dt) >= timedelta(minutes=30):
                        return 'review'
                except (ValueError, TypeError):
                    pass
        return ''

    @staticmethod
    def project(row):
        row = dict(row)
        elapsed = None
        if row.get('finished_at'):
            elapsed = max(0, int((datetime.fromisoformat(row['finished_at']) -
                                  datetime.fromisoformat(row['created_at'])).total_seconds()))
        raw_limit = row.get('concurrent_limit')
        concurrent_limit = raw_limit if isinstance(raw_limit, int) and 1 <= raw_limit <= 20 else 4
        error_detail = json.loads(row.get('error_json') or 'null')
        try:
            params_obj = json.loads(row.get('params_json') or '{}')
            if not isinstance(params_obj, dict):
                params_obj = {}
        except (ValueError, TypeError):
            params_obj = {}
        try:
            input_thumbs = json.loads(row.get('input_thumbs_json') or '[]')
            if not isinstance(input_thumbs, list):
                input_thumbs = []
        except (ValueError, TypeError):
            input_thumbs = []
        gallery_hidden = bool(row.get('gallery_hidden'))
        raw_out_count = row.get('output_count')
        output_count = (
            max(1, min(4, int(raw_out_count)))
            if row['state'] == 'completed' and raw_out_count is not None
            else (1 if row['state'] == 'completed' else 0)
        )
        return {'schema_version': 1, 'call_id': row['id'], 'task_id': row['task_id'],
                'account_id': row['account_id'], 'model_id': row['model_id'],
                'account_name': row.get('account_name'), 'account_status': row.get('account_status'),
                'concurrent_limit': concurrent_limit,
                'media': 'image', 'operation': row.get('action', 'generate'), 'duration_seconds': elapsed,
                'duration_source': 'local_elapsed' if elapsed is not None else 'unknown',
                'state': row['state'], 'accepted': None if row['accepted'] is None else bool(row['accepted']),
                'revision': row['revision'], 'reason_code': row.get('reason_code') or row.get('diagnostic_code'),
                'error': error_detail,
                'prompt': row.get('prompt') or '',
                'params': params_obj,
                'source': row.get('source') or 'mcp',
                'thumb_data_url': row.get('thumb_data_url'),
                'output_count': output_count,
                'input_thumbs': input_thumbs,
                'gallery_hidden': gallery_hidden,
                'cleanup_kind': Calls.cleanup_kind(row),
                'budget': {'amount': row['budget_amount'], 'unit': 'USD', 'source': 'unknown'},
                'settlement': {'amount': row['settlement_amount'], 'unit': 'USD',
                               'source': row['settlement_source']},
                'created_at': row['created_at'], 'updated_at': row['updated_at']}

    def get(self, organization, call_id, caller=None):
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM channel_calls WHERE organization_id=? AND id=?',
                             (organization, call_id)).fetchone()
        if row is None or (caller is not None and row['caller_id'] != caller):
            raise KeyError('call_not_found')
        return dict(row)

    def by_operation(self, organization, caller, operation):
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM channel_calls WHERE organization_id=? AND caller_id=? AND operation_id=?',
                             (organization, caller, operation)).fetchone()
        if row is None:
            raise KeyError('call_not_found')
        return self.project(row)

    def find_call(self, organization, identifier):
        if not isinstance(identifier, str) or not identifier.strip():
            raise KeyError('call_not_found')
        ident = identifier.strip()
        with self.store.connect() as db:
            row = db.execute('SELECT * FROM channel_calls WHERE organization_id=? AND id=?',
                             (organization, ident)).fetchone()
            if row is None:
                row = db.execute(
                    "SELECT * FROM channel_calls WHERE organization_id=? AND task_id=? AND caller_id!='video-mcp' "
                    'ORDER BY created_at DESC, id LIMIT 1',
                    (organization, ident),
                ).fetchone()
        if row is None or row['caller_id'] == 'video-mcp':
            raise KeyError('call_not_found')
        return dict(row)

    def stage_input(self, organization, data_url):
        parsed = parse_data_url(data_url, source=True)
        canonical_url = f"data:{parsed['mime_type']};base64,{parsed['data']}"
        thumb = make_webp_thumb(parsed['data'], max_edge=240, quality=80)
        ciphertext = self.store.cipher.encrypt(canonical_url.encode('utf-8'))
        input_id = str(uuid.uuid4())
        timestamp = now()
        cutoff = (datetime.now(UTC) - timedelta(hours=2)).isoformat()
        with self.store.connect() as db:
            db.execute('DELETE FROM channel_staged_inputs WHERE created_at<?', (cutoff,))
            db.execute(
                'INSERT INTO channel_staged_inputs (input_id,organization_id,data_ciphertext,thumb_data_url,created_at) '
                'VALUES (?,?,?,?,?)',
                (input_id, organization, ciphertext, thumb, timestamp),
            )
        return {'schema_version': 1, 'input_id': input_id, 'thumb_data_url': thumb}

    def resolve_staged_input(self, organization, input_id):
        if not isinstance(input_id, str) or not input_id.strip():
            raise KeyError('input_not_found')
        with self.store.connect() as db:
            row = db.execute(
                'SELECT data_ciphertext FROM channel_staged_inputs WHERE organization_id=? AND input_id=?',
                (organization, input_id.strip()),
            ).fetchone()
        if row is None:
            raise KeyError('input_not_found')
        data_url = self.store.cipher.decrypt(row['data_ciphertext']).decode('utf-8')
        return parse_data_url(data_url, source=True)

    def list(self, organization, *, account=None, state=None, search='', offset=0, limit=50,
             media=None, created_from=None, created_before=None,
             model_id=None, operation=None, source=None, exclude_hidden=False):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('invalid_pagination')
        if type(exclude_hidden) is not bool:
            raise ValueError('invalid_filter')
        if state is not None and state not in {'acceptance_unknown', 'queued', 'in_queue', 'in_progress',
                                               'completed', 'failed', 'rejected'}:
            raise ValueError('invalid_state')
        if media not in {None, '', 'image', 'video', 'music', 'speech'}:
            raise ValueError('invalid_media')
        if operation not in {None, '', 'generate', 'edit'}:
            raise ValueError('invalid_filter')
        if source not in {None, '', 'mcp', 'studio_ui'}:
            raise ValueError('invalid_filter')
        if model_id not in {None, ''} and (not isinstance(model_id, str) or len(model_id) > 200):
            raise ValueError('invalid_filter')
        bounds = []
        for value in (created_from, created_before):
            if not value:
                bounds.append(None)
                continue
            try:
                timestamp = datetime.fromisoformat(value)
                if timestamp.tzinfo is None:
                    raise ValueError('timezone_required')
                bounds.append(timestamp.astimezone(UTC).isoformat())
            except (ValueError, TypeError):
                raise ValueError('invalid_date_filter') from None
        if all(bounds) and bounds[0] >= bounds[1]:
            raise ValueError('invalid_date_range')
        where, values = ['c.organization_id=?', "c.caller_id!='video-mcp'"], [organization]
        if exclude_hidden:
            where.append('COALESCE(c.gallery_hidden, 0)=0')
        if account:
            where.append('c.account_id=?')
            values.append(account)
        if state:
            where.append('c.state=?')
            values.append(state)
        if model_id:
            where.append('c.model_id=?')
            values.append(model_id)
        if operation:
            where.append('c.action=?')
            values.append(operation)
        if source:
            where.append('c.source=?')
            values.append(source)
        if search:
            where.append(
                '(instr(LOWER(c.task_id),LOWER(?))>0 OR instr(LOWER(c.model_id),LOWER(?))>0 '
                'OR instr(LOWER(c.id),LOWER(?))>0 OR instr(LOWER(COALESCE(a.name,\'\')),LOWER(?))>0 '
                'OR instr(LOWER(COALESCE(c.prompt,\'\')),LOWER(?))>0)'
            )
            values.extend([search] * 5)
        if media and media != 'image':
            where.append('0=1')
        for bound, comparison in zip(bounds, ('>=', '<')):
            if bound:
                where.append('c.created_at' + comparison + '?')
                values.append(bound)
        query = (' FROM channel_calls c LEFT JOIN channel_accounts a ON '
                 'a.id=c.account_id AND a.organization_id=c.organization_id WHERE ' + ' AND '.join(where))
        with self.store.connect() as db:
            # Both the page and full-filter summary come from the same read snapshot.
            db.execute('BEGIN')
            amounts = db.execute('SELECT budget_amount,settlement_amount' + query, values).fetchall()
            raw_rows = db.execute('SELECT c.*,a.name AS account_name,a.status AS account_status' + query +
                                  ' ORDER BY c.created_at DESC,c.id LIMIT ? OFFSET ?',
                                  [*values, limit, offset]).fetchall()
            account_options = db.execute('SELECT id AS account_id,name,status FROM channel_accounts '
                                         'WHERE organization_id=? AND (status!="archived" OR EXISTS ('
                                         'SELECT 1 FROM channel_calls c WHERE c.account_id=channel_accounts.id '
                                         'AND c.organization_id=channel_accounts.organization_id)) '
                                         'ORDER BY name,id', (organization,)).fetchall()
        rows = [dict(r) for r in raw_rows]
        missing = [r for r in rows if r.get('state') == 'completed' and not r.get('thumb_data_url')]
        if missing:
            with self.store.connect() as db:
                has_res = db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_results'"
                ).fetchone()
                if has_res:
                    for item in missing:
                        res = db.execute(
                            'SELECT ciphertext FROM channel_results WHERE call_id=?', (item['id'],)
                        ).fetchone()
                        if res is None:
                            continue
                        try:
                            img_obj = json.loads(self.store.cipher.decrypt(res['ciphertext']))
                            thumb = make_webp_thumb(img_obj['data'], max_edge=360, quality=82)
                            db.execute('UPDATE channel_calls SET thumb_data_url=? WHERE id=?', (thumb, item['id']))
                            item['thumb_data_url'] = thumb
                        except Exception:
                            continue
        def total(field):
            known = [Decimal(row[field]) for row in amounts if row[field] is not None]
            return {'amount': format(sum(known, Decimal(0)), 'f') if known or not amounts else None,
                    'unit': 'USD', 'unknown_count': len(amounts) - len(known)}
        return {'schema_version': 1, 'items': [self.project(row) for row in rows], 'total': len(amounts),
                'accounts': [dict(row) for row in account_options],
                'summary': {'task_count': len(amounts), 'budget': total('budget_amount'),
                            'settlement': total('settlement_amount')}}

    search = list

    def reserve(self, organization, caller, operation, task, model, payload, account_id, ceiling, *,
                action="generate", source="mcp", initial_state="acceptance_unknown", video_scope=None):
        if action not in {'generate', 'edit'}:
            raise ValueError('invalid_operation')
        if source not in {'mcp', 'studio_ui'} or initial_state not in {'acceptance_unknown', 'queued'}:
            raise ValueError('invalid_operation')
        # A ceiling is a reservation, never a fabricated preflight estimate or settlement.
        if ceiling is None:
            raise Conflict('cost_unknown')
        ceiling = amount(ceiling)
        if Decimal(ceiling) <= 0:
            raise Conflict('cost_unknown')
        canonical = json.dumps([task, model, payload, account_id, ceiling, action],
                               sort_keys=True, separators=(',', ':'), ensure_ascii=False)
        digest = hashlib.sha256(canonical.encode()).hexdigest()
        prompt_text = str(payload.get('prompt') or '')[:16000] if isinstance(payload, dict) else ''
        params_json = json.dumps(
            sanitize_params_for_storage(payload if isinstance(payload, dict) else None),
            ensure_ascii=False, separators=(',', ':'),
        )
        input_thumbs = []
        if isinstance(payload, dict) and isinstance(payload.get('images'), list):
            for img_item in payload['images'][:4]:
                if isinstance(img_item, dict) and img_item.get('data'):
                    try:
                        input_thumbs.append(make_webp_thumb(img_item['data'], max_edge=240, quality=80))
                    except Exception:
                        continue
        input_thumbs_json = json.dumps(input_thumbs, separators=(',', ':'))
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous = db.execute('SELECT * FROM channel_calls WHERE organization_id=? AND caller_id=? AND operation_id=?',
                                  (organization, caller, operation)).fetchone()
            if previous:
                if previous['digest'] != digest:
                    raise Conflict('idempotency_conflict')
                return dict(previous), False
            if account_id:
                account = Accounts.row(db, organization, account_id)
            else:
                account = db.execute('SELECT * FROM channel_accounts WHERE organization_id=? AND is_default=1',
                                     (organization,)).fetchone()
            if account is None:
                raise Conflict('account_required')
            if account['status'] != 'active':
                raise Conflict('account_disabled')
            if account['authorization_state'] != 'active':
                raise Conflict('authorization_not_verified')
            # All keys sharing a quota subject share the same locked accounting boundary.
            peers = db.execute('SELECT registration_json FROM channel_accounts WHERE organization_id=? AND quota_subject_id=?',
                               (organization, account['quota_subject_id'])).fetchall()
            limits = [Decimal(data['budget_limit']) for peer in peers
                      if (data := json.loads(peer['registration_json'])).get('budget_limit') is not None]
            daily_limits = [data['daily_limit'] for peer in peers
                            if (data := json.loads(peer['registration_json'])).get('daily_limit') is not None]
            if daily_limits:
                count = db.execute('SELECT COUNT(*) FROM channel_calls WHERE organization_id=? AND '
                                   'quota_subject_id=? AND created_at>=?',
                                   (organization, account['quota_subject_id'], datetime.now(UTC).date().isoformat())).fetchone()[0]
                if count >= min(daily_limits):
                    raise Conflict('daily_limit_reached')
            charges = db.execute('SELECT reservation_amount,settlement_amount,reservation_unknown FROM channel_calls '
                                 'WHERE organization_id=? AND quota_subject_id=?',
                                 (organization, account['quota_subject_id'])).fetchall()
            if limits and any(row['reservation_unknown'] and row['settlement_amount'] is None for row in charges):
                raise Conflict('historical_cost_unknown')
            committed = sum((Decimal(row['settlement_amount']) if row['settlement_amount'] is not None
                             else Decimal(row['reservation_amount']) for row in charges), Decimal(0))
            if limits and committed + Decimal(ceiling) > min(limits):
                raise Conflict('budget_exceeded')
            account_reg = json.loads(account['registration_json']) if account['registration_json'] else {}
            raw_limit = account_reg.get('concurrent_limit')
            concurrent_limit = int(raw_limit) if isinstance(raw_limit, (int, str)) and str(raw_limit).isdigit() and 1 <= int(raw_limit) <= 20 else 4
            if video_scope:
                active = db.execute("SELECT COUNT(*) FROM channel_calls WHERE organization_id=? AND "
                                    "account_id=? AND state IN ('acceptance_unknown','queued','in_queue','in_progress')",
                                    (organization, account['id'])).fetchone()[0]
                if active >= concurrent_limit:
                    raise Conflict('concurrency_limit')
            call_id, timestamp = str(uuid.uuid4()), now()
            db.execute('''INSERT INTO channel_calls
                (id,organization_id,caller_id,operation_id,digest,task_id,account_id,credential_version,
                 quota_subject_id,model_id,state,reservation_amount,created_at,updated_at,api_url,proxy_json,
                 action,concurrent_limit,prompt,params_json,source,input_thumbs_json)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
                (call_id, organization, caller, operation, digest, task, account['id'],
                 account['credential_version'], account['quota_subject_id'], model, initial_state,
                 ceiling, timestamp, timestamp, account['api_url'], account['proxy_json'],
                 action, concurrent_limit, prompt_text, params_json, source, input_thumbs_json))
            if video_scope:
                db.execute('INSERT INTO video_receipts(call_id,project,rate_version) VALUES (?,?,?)',
                           (call_id, *video_scope))
            return dict(db.execute('SELECT * FROM channel_calls WHERE id=?', (call_id,)).fetchone()), True

    def credential(self, row):
        # Recovery uses the pinned version even after account rotation, disabling or archival.
        with self.store.connect() as db:
            key = db.execute('SELECT ciphertext FROM channel_account_credentials WHERE account_id=? AND version=?',
                             (row['account_id'], row['credential_version'])).fetchone()
        if key is None:
            raise Conflict('recovery_credentials_unavailable')
        return self.store.cipher.decrypt(key['ciphertext']).decode()

    def accepted(self, call_id, remote):
        with self.store.connect() as db:
            db.execute("UPDATE channel_calls SET provider_request_id=?,state='queued',accepted=1,"
                       "revision=revision+1,updated_at=? WHERE id=? AND accepted IS NULL",
                       (remote, now(), call_id))

    def diagnosed(self, call_id, stage, code, status=None, request_id=None):
        # Finite codes only: never persist exception text, response bodies or credentials.
        if stage not in {'prepare', 'transport', 'response', 'decode', 'poll'} or code not in {
                'request_preparation_failed', 'proxy_unavailable', 'upstream_timeout',
                'upstream_transport_error', 'upstream_http_error', 'invalid_image_response',
                'missing_task_id', 'style_upload_failed'}:
            raise ValueError('invalid_diagnostic')
        if status is not None and (type(status) is not int or not 100 <= status <= 599):
            raise ValueError('invalid_diagnostic_status')
        import re
        if not isinstance(request_id, str) or not re.fullmatch(
                r'(?:req_[A-Za-z0-9_-]{1,120}|[0-9a-fA-F]{16,64}|'
                r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})', request_id):
            request_id = None
        with self.store.connect() as db:
            db.execute('UPDATE channel_calls SET diagnostic_code=?,diagnostic_stage=?,upstream_status=?,'
                       'provider_request_id=COALESCE(?,provider_request_id),updated_at=?,revision=revision+1 '
                       "WHERE id=? AND state NOT IN ('completed','failed')",
                       (code, stage, status, request_id, now(), call_id))

    def rejected(self, call_id, reason=None):
        with self.store.connect() as db:
            db.execute("UPDATE channel_calls SET state='rejected',accepted=0,reservation_amount='0',reservation_unknown=0,"
                       "reason_code=?,revision=revision+1,updated_at=?,finished_at=? WHERE id=? AND accepted IS NULL",
                       (reason, timestamp := now(), timestamp, call_id))

    def cleanup_unknown(self, organization, caller, operation_ids=None):
        timestamp = now()
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            query = "SELECT id, operation_id FROM channel_calls WHERE organization_id=? AND caller_id=? AND state='acceptance_unknown'"
            params = [organization, caller]
            if operation_ids is not None:
                if not operation_ids:
                    return {'schema_version': 1, 'cleaned_count': 0, 'completed_operations': [], 'rejected_operations': []}
                placeholders = ','.join('?' for _ in operation_ids)
                query += f' AND operation_id IN ({placeholders})'
                params.extend(operation_ids)
            rows = db.execute(query, params).fetchall()
            has_res = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='channel_results'").fetchone()
            completed_ops, rejected_ops = [], []
            for row in rows:
                cid, op_id = row['id'], row['operation_id']
                res_row = db.execute('SELECT 1 FROM channel_results WHERE call_id=?', (cid,)).fetchone() if has_res else None
                if res_row is not None:
                    db.execute("UPDATE channel_calls SET state='completed',accepted=1,updated_at=?,finished_at=?,revision=revision+1 WHERE id=?",
                               (timestamp, timestamp, cid))
                    completed_ops.append(op_id)
                else:
                    db.execute("UPDATE channel_calls SET state='rejected',accepted=0,reservation_amount='0',reservation_unknown=0,"
                               "revision=revision+1,updated_at=?,finished_at=? WHERE id=? AND accepted IS NULL",
                               (timestamp, timestamp, cid))
                    rejected_ops.append(op_id)
        return {
            'schema_version': 1,
            'cleaned_count': len(rejected_ops),
            'completed_operations': completed_ops,
            'rejected_operations': rejected_ops,
        }

    def observed(self, call_id, state):
        if state not in {'in_queue', 'in_progress', 'completed', 'failed'}:
            raise ValueError('invalid_call_state')
        with self.store.connect() as db:
            timestamp = now()
            db.execute("UPDATE channel_calls SET state=?,updated_at=?,finished_at=?,revision=revision+1 "
                       "WHERE id=? AND accepted=1 AND state NOT IN ('completed','failed') AND state!=?",
                       (state, timestamp, timestamp if state in {'completed', 'failed'} else None, call_id, state))
