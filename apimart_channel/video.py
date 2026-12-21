"""Video-only execution listener. No dashboard or public recovery operations."""
import hashlib
import json
import re
import time
from datetime import datetime
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation

import httpx
from starlette.responses import Response

from .accounts import Accounts
from .profile import origin
from .proxy import ProxyUnavailable
from .store import Conflict, now
from .video_models import MIB, MUSE, PIX, directory, require, trusted_url, wire

CALLER = "video-mcp"
ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}")
MAX_RESULT = 128 * MIB


def identity(value):
    require(isinstance(value, str) and ID.fullmatch(value), "invalid_identity")
    return value


def amount(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        raise ValueError("invalid_price") from None
    require(number.is_finite() and 0 < number <= 1000000 and number.as_tuple().exponent >= -8)
    return number


def configured(env):
    # Explicit per-model opt-in, separate from discovery and from image pricing.
    return {k for k in (PIX, MUSE) if k in env.get("APIMART_VIDEO_MODELS", "").split(",")
            and env.get("APIMART_VIDEO_RATES") and env.get("APIMART_VIDEO_OUTPUT_HOSTS")}


def quote_key(payload):
    return "|".join(map(str, [payload["model"], payload["resolution"], payload["duration"],
        int(payload.get("audio", payload.get("generate_audio"))), int(payload.get("nsfw_check", False)),
        payload.get("generation_type") or ("frame" if "image_urls" in payload else
        "reference" if any(k.endswith("_references") for k in payload) else "text_to_video"),
        *[len(payload.get(k, [])) for k in ("image_urls", "video_urls", "audio_urls", "document_urls",
                                            "image_references", "video_references", "audio_references")],
        int("extend_from_task_id" in payload)]))


def available_output(data, hosts):
    item = data["result"]["videos"][0]
    urls = item["url"]
    require(isinstance(urls, list))
    url = trusted_url(urls[0], hosts)
    expires = item.get("expires_at")
    if expires is not None:
        if isinstance(expires, str) and not expires.isdigit():
            stamp = datetime.fromisoformat(expires)
            require(stamp.tzinfo is not None)
            expires = stamp.timestamp()
        require(float(expires) > time.time(), "output_expired")
    return url


class Video:
    def __init__(self, service, env):
        self.service = service
        self.calls = service.calls
        self.store = self.calls.store
        self.inputs = set(env.get("APIMART_VIDEO_INPUT_HOSTS", "").split(","))
        self.outputs = set(env.get("APIMART_VIDEO_OUTPUT_HOSTS", "").split(","))
        self.enabled = configured(env)
        self.rates = json.loads(env.get("APIMART_VIDEO_RATES") or "{}")
        self.moderate = env.get("APIMART_VIDEO_MODERATE") == "1"
        with self.store.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS video_receipts(
                call_id TEXT PRIMARY KEY, project TEXT NOT NULL, rate_version TEXT NOT NULL,
                collection TEXT NOT NULL DEFAULT 'pending', evidence BLOB, sha256 TEXT,
                original BLOB, size INTEGER, duration REAL, artifact_version TEXT,
                FOREIGN KEY(call_id) REFERENCES channel_calls(id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS video_recovery(
                call_id TEXT NOT NULL, operation_id TEXT NOT NULL, PRIMARY KEY(call_id,operation_id))""")
            # The execution listener has exclusive ownership of the state DB at startup.
            db.execute("UPDATE video_receipts SET collection='failed' WHERE collection='collecting'")

    def source(self, org, project, account, task):
        with self.store.connect() as db:
            rows = db.execute("""SELECT c.provider_request_id AS task,r.size AS bytes,r.duration,
                       c.api_url,c.proxy_json,c.credential_version,c.quota_subject_id
                FROM channel_calls c JOIN video_receipts r ON r.call_id=c.id
                WHERE c.organization_id=? AND c.caller_id=? AND r.project=? AND c.account_id=?
                AND c.task_id=? AND c.model_id=? AND c.state='completed'
                AND r.artifact_version IS NOT NULL""",
                (org, CALLER, project, account, identity(task), MUSE)).fetchall()
        if len(rows) != 1:
            raise Conflict("source_unavailable")
        return dict(rows[0])

    @contextmanager
    def transport(self, row):
        with self.store.connect() as db:
            acc = Accounts.row(db, row["organization_id"], row["account_id"])
            if any(row[k] != acc[k] for k in ("api_url", "proxy_json", "quota_subject_id", "credential_version")):
                raise Conflict("binding_changed")
        with self.service.transport(row["organization_id"], json.loads(row["proxy_json"])) as client:
            yield client, origin(row["api_url"]), {"Authorization": "Bearer " + self.calls.credential(row)}

    def submit(self, org, project, value, preflight=False):
        fields = {"account_id", "model", "parameters", "price_ceiling", "budget_limit"}
        require(set(value) == (fields if preflight else fields | {"operation_id", "task_id"}))
        account = identity(value["account_id"])
        model = value["model"]
        if not isinstance(model, str) or model not in self.enabled:
            raise Conflict("video_model_disabled")
        params = value["parameters"]
        require(isinstance(params, dict))
        source = self.source(org, project, account, params["source_video_task_id"]) if (
            "source_video_task_id" in params) else None
        payload = wire(model, params, self.inputs, source, self.moderate)
        rate = self.rates.get(account, {}).get(quote_key(payload))
        if not rate:
            raise Conflict("cost_unknown")
        price = amount(rate["usd"])
        version = identity(rate["version"])
        for field in ("price_ceiling", "budget_limit"):
            if preflight and value[field] is None:
                continue
            if price > amount(value[field]):
                raise Conflict("budget_exceeded")
        if preflight:
            with self.store.connect() as db:
                acc = Accounts.row(db, org, account)
                if acc["status"] != "active" or acc["authorization_state"] != "active":
                    raise Conflict("account_unavailable")
            return dict(model=model, route="apimart", status="validated", estimate_usd=str(price),
                        rate_version=version, reserved=False)
        # Expiring signatures are transport data, not request identity.
        canonical = json.loads(json.dumps(params))
        for group in canonical.get("references", {}).values():
            for ref in group:
                ref.pop("url")
        row, fresh = self.calls.reserve(org, CALLER, identity(value["operation_id"]),
            identity(value["task_id"]), model, {"project": project, "parameters": canonical,
            "rate_version": version, "moderate": self.moderate}, account, str(price),
            video_scope=(project, version))
        if fresh:
            submitted = False
            try:
                with self.transport(row) as (client, base, headers):
                    if source:
                        require(all(source[k] == row[k] for k in
                                    ("api_url", "proxy_json", "credential_version", "quota_subject_id")))
                        remote = source["task"]
                        check = client.get(base + "/tasks/" + remote, headers=headers, follow_redirects=False)
                        check.raise_for_status()
                        reply = check.json()
                        data = reply["data"]
                        require(reply.get("code", 200) == 200 and data.get("id", remote) == remote
                                and data["status"] == "completed")
                        available_output(data, self.outputs)
                    if model == MUSE:
                        headers["Idempotency-Key"] = row["id"]
                    submitted = True
                    res = client.post(base + "/videos/generations", headers=headers, json=payload,
                                      follow_redirects=False)
                    if res.status_code in (400, 401, 403, 422):
                        self.calls.rejected(row["id"], "upstream_rejected")
                    elif res.status_code == 200:
                        data = res.json()
                        if data["code"] == 200:
                            self.calls.accepted(row["id"], identity(data["data"][0]["task_id"]))
            except ProxyUnavailable:
                self.calls.rejected(row["id"], "proxy_unavailable")
            except (httpx.HTTPError, ValueError, TypeError, IndexError, KeyError, AttributeError, Conflict):
                # After sending, the request might already have been accepted. Never resend.
                if not submitted:
                    self.calls.rejected(row["id"], "source_unavailable" if source else "binding_changed")
        return self.snapshot(org, project, row["id"])

    def lookup(self, org, project, call):
        row = self.calls.get(org, call, CALLER)
        with self.store.connect() as db:
            receipt = db.execute("""SELECT collection,sha256,size,rate_version,artifact_version
                FROM video_receipts WHERE call_id=? AND project=?""", (call, project)).fetchone()
        if not receipt:
            raise KeyError("call_not_found")
        return row, dict(receipt)

    def snapshot(self, org, project, call):
        row, receipt = self.lookup(org, project, call)
        return dict(receipt, call_id=call, task_id=row["task_id"], model=row["model_id"],
                    status=row["state"], accepted=row["accepted"], estimate_usd=row["reservation_amount"],
                    settlement_usd=row["settlement_amount"], reason_code=row["reason_code"])

    def poll(self, org, project, call):
        row, _ = self.lookup(org, project, call)
        if row["state"] in {"queued", "in_queue", "in_progress"} and row["provider_request_id"]:
            try:
                with self.transport(row) as (client, base, headers):
                    remote = row["provider_request_id"]
                    res = client.get(base + "/tasks/" + remote, headers=headers, follow_redirects=False)
                    res.raise_for_status()
                    reply = res.json()
                    data = reply["data"]
                    require(reply.get("code", 200) == 200 and data.get("id", remote) == remote)
                    status = data["status"]
                    if status == "completed":
                        self.collect(call, data, client)
                    elif status in ("pending", "processing", "failed"):
                        self.calls.observed(call, {"pending": "in_queue", "processing": "in_progress",
                                                   "failed": "failed"}[status])
            except (ProxyUnavailable, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
                pass
        return self.snapshot(org, project, call)

    def collect(self, call, data, client):
        # Persist generation before first collection. A crash can never re-arm the claim.
        evidence = self.store.cipher.encrypt(json.dumps({"id": data.get("id"), "status": "completed",
            "result": data.get("result")}, separators=(",", ":")).encode())
        with self.store.connect() as db:
            if not db.execute("""UPDATE channel_calls SET state='completed',revision=revision+1,
                updated_at=?,finished_at=?
                WHERE id=? AND state IN ('queued','in_progress','in_queue')""", (now(), now(), call)).rowcount:
                return
            db.execute("UPDATE video_receipts SET collection='collecting',evidence=? WHERE call_id=?",
                       (evidence, call))
        self.download(call, data, client)

    def recover(self, org, project, call, proof):
        row, receipt = self.lookup(org, project, call)
        require(set(proof) == {"operation_id"} and re.fullmatch("[0-9a-f]{32}", proof["operation_id"]))
        if row["state"] != "completed" or not row["provider_request_id"]:
            raise Conflict("recovery_unavailable")
        if receipt["collection"] == "saved":
            return self.snapshot(org, project, call)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("INSERT OR IGNORE INTO video_recovery VALUES (?,?)",
                              (call, proof["operation_id"])).rowcount:
                raise Conflict("operation_replayed")
            if not db.execute("UPDATE video_receipts SET collection='collecting' "
                              "WHERE call_id=? AND collection='failed'", (call,)).rowcount:
                raise Conflict("recovery_unavailable")
        try:
            with self.transport(row) as (client, base, headers):
                remote = row["provider_request_id"]
                result = client.get(base + "/tasks/" + remote, headers=headers, follow_redirects=False)
                result.raise_for_status()
                reply = result.json()
                data = reply["data"]
                require(reply.get("code", 200) == 200 and data.get("id", remote) == remote
                        and data["status"] == "completed")
                self.download(call, data, client)
        except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError, Conflict):
            with self.store.connect() as db:
                db.execute("UPDATE video_receipts SET collection='failed' WHERE call_id=?", (call,))
            raise Conflict("recovery_unavailable") from None
        return self.snapshot(org, project, call)

    def download(self, call, data, client):
        try:
            url = available_output(data, self.outputs)
            with client.stream("GET", url, follow_redirects=False, headers={"Accept-Encoding": "identity"}) as res:
                require(res.status_code == 200 and res.headers.get("content-encoding", "identity") == "identity")
                buf = bytearray()
                for chunk in res.iter_bytes(65536):
                    require(len(buf) + len(chunk) <= MAX_RESULT)
                    buf.extend(chunk)
                require(buf and int(res.headers.get("content-length", len(buf))) == len(buf))
        except (httpx.HTTPError, ValueError, TypeError, KeyError, IndexError, AttributeError):
            with self.store.connect() as db:
                db.execute("UPDATE video_receipts SET collection='failed' WHERE call_id=?", (call,))
            return
        with self.store.connect() as db:
            db.execute("""UPDATE video_receipts SET collection='saved',original=?,sha256=?,size=?,
                evidence=NULL WHERE call_id=?""",
                (self.store.cipher.encrypt(bytes(buf)), hashlib.sha256(buf).hexdigest(), len(buf), call))

    def original(self, org, project, call):
        _, receipt = self.lookup(org, project, call)
        with self.store.connect() as db:
            row = db.execute("SELECT original FROM video_receipts WHERE call_id=?", (call,)).fetchone()
        if not row["original"]:
            raise Conflict("original_unavailable")
        return Response(self.store.cipher.decrypt(row["original"]), media_type="application/octet-stream",
                        headers={"Cache-Control": "no-store", "X-Content-SHA256": receipt["sha256"]})

    def acknowledge(self, org, project, call, proof):
        _, receipt = self.lookup(org, project, call)
        version = identity(proof["artifact_version"])
        require(receipt["collection"] == "saved" and proof["sha256"] == receipt["sha256"]
                and proof["size"] == receipt["size"] and type(proof["duration"]) in (float, int)
                and 0 < proof["duration"] < 86400)
        with self.store.connect() as db:
            if not db.execute("""UPDATE video_receipts SET artifact_version=?,duration=?,original=NULL
                WHERE call_id=? AND (artifact_version IS NULL OR (artifact_version=? AND duration=?))""",
                (version, proof["duration"], call, version, proof["duration"])).rowcount:
                raise Conflict("artifact_version_conflict")
        return self.snapshot(org, project, call)
