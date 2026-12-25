import json
import unittest

import httpx
from starlette.testclient import TestClient

import test_apimart_channel as images
from apimart_channel.server import create_execution
from apimart_channel.video import quote_key
from apimart_channel.video_models import wire, MUSE, PIX, MIB


def ref(fmt="jpg", **fields):
    return dict({"url": "https://media.example/file", "artifact_id": "asset", "version": "v1",
                 "width": 1920, "height": 1080, "format": fmt, "duration": 3, "bytes": 30}, **fields)


def params(mode="text_to_video", **refs):
    return dict(mode=mode, prompt="ocean", aspect_ratio="16:9", duration_seconds=5, references=refs)


def build(model, p):
    return wire(model, p, {"media.example"})


class VideoModels(unittest.TestCase):
    def test_pixverse(self):
        self.assertEqual(build(PIX, params()), dict(model=PIX, prompt="ocean", aspect_ratio="16:9",
                                                     duration=5, resolution="720p", audio=False))
        one = params("frame", images=[ref()]) | dict(aspect_ratio="auto", prompt="", duration_seconds=3)
        self.assertEqual(build(PIX, one), dict(model=PIX, duration=3, resolution="720p", audio=False,
                                              image_urls=["https://media.example/file"]))
        visual = params("reference", images=[ref(ref_name="boat")], videos=[ref("mov", duration=30)],
                        audios=[ref("aac", duration=30)]) | dict(prompt="@boat moves", duration_seconds=60)
        self.assertEqual(build(PIX, visual)["image_references"][0]["ref_name"], "boat")
        sound = params("reference", audios=[ref("wav")]) | dict(prompt="")
        self.assertFalse(build(PIX, sound)["audio"])
        for bad in (sound | dict(aspect_ratio="auto"), one | dict(duration_seconds=2),
                    visual | dict(duration_seconds=61), visual | dict(prompt="@other moves"),
                    params("reference", audios=[ref("wav", duration=2.999)]),
                    params("reference", videos=[ref("mp4", duration=16)] * 2),
                    params("reference", images=[ref(ref_name="x")], audios=[ref("wav", ref_name="x")]),
                    params("reference", images=[ref("gif")]), params("reference", images=[ref()] * 31),
                    params("reference", images=[ref(url="https://internal.example/private")])):
            with self.assertRaises(ValueError):
                build(PIX, bad)

    def test_muse(self):
        for mode in ("text_to_video", "first_last", "frame", "image_to_video", "reference",
                     "video_to_video", "edit", "extend"):
            refs = {}
            if mode in ("frame", "image_to_video", "first_last"):
                refs["images"] = [ref()] * (2 if mode == "first_last" else 1)
            if mode in ("video_to_video", "edit", "extend"):
                refs["videos"] = [ref("webm")]
            if mode == "reference":
                refs["documents"] = [ref("pdf", bytes=10*MIB)] * 10
            result = build(MUSE, params(mode, **refs) | dict(duration_seconds=4))
            self.assertEqual(result["generation_type"], mode)
            self.assertTrue(result["generate_audio"])
        self.assertEqual(build(MUSE, params() | dict(duration_seconds=30))["duration"], 30)
        for bad in (params() | dict(prompt=" "), params() | dict(duration_seconds=31),
                    params("reference", documents=[ref("pdf")] * 11),
                    params("reference", documents=[ref("pdf", bytes=10*MIB + 1)] * 10),
                    params("reference", audios=[ref("wav")]) | dict(prompt="@File1"),
                    params("first_last", images=[ref()]), params("extend"),
                    params("edit", videos=[ref("mp4", duration=121)])):
            with self.assertRaises(ValueError):
                build(MUSE, bad)


class VideoCalls(unittest.TestCase):
    def setUp(self):
        base = self.base = images.APIMartChannelTests()
        base.setUp()
        self.addCleanup(base.tearDown)
        account = base._create_default_account()
        self.requests = []
        self.fail = None
        self.client = httpx.Client(transport=httpx.MockTransport(self.handler))
        self.addCleanup(self.client.close)
        base.service.client = self.client
        self.env = {"APIMART_VIDEO_EXECUTION_TOKEN": "v"*40, "APIMART_VIDEO_MODELS": PIX + "," + MUSE,
                    "APIMART_VIDEO_OUTPUT_HOSTS": "output.example",
                    "APIMART_VIDEO_RATES": json.dumps({account: {
                        quote_key(build(model, params())): dict(version="fixture", usd="0.25")
                        for model in (PIX, MUSE)}})}
        rates = json.loads(self.env["APIMART_VIDEO_RATES"])
        source = {"task": "task_example", "duration": 5, "bytes": 8}
        self.extend = params("extend") | {"source_video_task_id": "task"}
        rates[account][quote_key(wire(MUSE, self.extend, set(), source))] = dict(version="fixture", usd="0.25")
        self.env["APIMART_VIDEO_RATES"] = json.dumps(rates)
        self.http = TestClient(create_execution(base.service, base.exec_token, video_env=self.env))
        self.addCleanup(self.http.close)
        self.headers = {"X-Caller-Id": "video-mcp", "X-Project-Id": "project",
                        "X-Organization-Id": base.org, "Authorization": "Bearer " + "v"*40}
        self.body = dict(model=MUSE, operation_id="op", task_id="task", account_id=account,
                         parameters=params())

    def handler(self, request):
        self.requests.append(request)
        if request.method == "POST":
            assert request.url.path == "/v1/videos/generations"
            if self.fail == "submit":
                raise httpx.ReadTimeout("lost")
            return httpx.Response(200, json={"code": 200, "data": [{"task_id": "task_example"}]})
        if request.url.host == "output.example":
            assert "authorization" not in request.headers
            return httpx.Response(403 if self.fail == "download" else 200, content=b"original")
        assert request.url.path == "/v1/tasks/task_example"
        if self.fail == "expired":
            return httpx.Response(200, json={"data": {"status": "completed", "result": {
                "videos": [{"url": ["https://output.example/file"], "expires_at": 1}]}}})
        return httpx.Response(200, json={"data": {"status": "completed", "result": {
            "videos": [{"url": ["https://output.example/file"]}]}}})

    def submit(self, **kw):
        return self.http.post("/v1/calls", headers=self.headers, json=self.body | kw)

    def test_lifecycle(self):
        self.assertEqual(len(self.http.get("/v1/capabilities", headers=self.headers).json()["capabilities"]), 2)
        res = self.submit()
        self.assertEqual(res.status_code, 200, res.text)
        call = res.json()["call_id"]
        self.assertEqual(self.requests[0].headers["Idempotency-Key"], call)
        self.assertEqual(self.submit().json()["call_id"], call)
        self.assertEqual(self.submit(parameters=params() | dict(prompt="new")).status_code, 409)
        self.assertEqual(len(self.requests), 1)
        path = "/v1/calls/" + call
        for name, val in (("X-Project-Id", "other"), ("X-Organization-Id", "other"),
                          ("X-Caller-Id", "image-mcp"), ("Authorization", "Bearer " + self.base.exec_token)):
            self.assertIn(self.http.get(path, headers=self.headers | {name: val}).status_code, [403, 404])
        self.assertEqual(self.http.get("/v1/calls/by-idempotency/op", headers=self.headers).json()["call_id"], call)
        data = self.http.get(path, headers=self.headers).json()
        self.assertEqual(data["collection"], "saved")
        self.assertEqual(self.http.get("/v1/calls/by-idempotency/op", headers=self.headers).json(), data)
        self.assertIsNone(data["settlement_usd"])
        self.assertEqual(self.http.get(path + "/result", headers=self.headers).content, b"original")
        proof = dict(artifact_version="v1", duration=5, size=8, sha256=data["sha256"])
        self.assertEqual(self.http.post(path + "/artifact-receipt", headers=self.headers, json=proof).status_code, 200)
        self.assertEqual(self.http.get(path + "/result", headers=self.headers).status_code, 409)
        with self.assertRaises(KeyError):
            self.base.service.calls.find_call(self.base.org, call)

    def test_history_is_scoped_and_checked_before_billing(self):
        path = "/v1/calls/" + self.submit().json()["call_id"]
        data = self.http.get(path, headers=self.headers).json()
        proof = dict(artifact_version="v1", duration=5, size=8, sha256=data["sha256"])
        self.assertEqual(self.http.post(path + "/artifact-receipt", headers=self.headers, json=proof).status_code, 200)
        child = dict(operation_id="child", task_id="child", parameters=self.extend)
        self.assertEqual(self.submit(**child, account_id="wrong").status_code, 409)
        self.assertEqual(self.http.post("/v1/calls", headers=self.headers | {"X-Project-Id": "other"},
                                        json=self.body | child).status_code, 409)
        self.fail = "expired"
        refused = self.submit(**child).json()
        self.assertEqual((refused["status"], refused["reason_code"], refused["estimate_usd"]),
                         ("rejected", "source_unavailable", "0"))
        self.assertEqual(sum(req.method == "POST" for req in self.requests), 1)
        self.fail = None
        new = child | dict(operation_id="fresh", task_id="fresh")
        self.assertEqual(self.submit(**new).json()["status"], "queued")
        self.assertEqual(json.loads(self.requests[-1].content)["extend_from_task_id"], "task_example")
        self.assertEqual(self.submit(**new).json()["status"], "queued")
        self.assertEqual(sum(req.method == "POST" for req in self.requests), 2)

    def test_no_retry(self):
        self.fail = "submit"
        self.assertEqual(self.submit().json()["status"], "acceptance_unknown")
        self.submit()
        self.assertEqual(len(self.requests), 1)

    def test_no_recollection(self):
        self.fail = "download"
        path = "/v1/calls/" + self.submit(model=PIX).json()["call_id"]
        for _ in range(3):
            data = self.http.get(path, headers=self.headers).json()
            self.assertEqual((data["status"], data["collection"]), ("completed", "failed"))
        self.assertEqual(len(self.requests), 3)

    def test_explicit_recovery_is_scoped_and_never_resubmits(self):
        self.fail = "download"
        path = "/v1/calls/" + self.submit().json()["call_id"]
        self.assertEqual(self.http.get(path, headers=self.headers).json()["collection"], "failed")
        self.fail = None
        def recover(project):
            return self.http.post(path + "/recover", headers=self.headers | {"X-Project-Id": project},
                                  json={"operation_id": "b" * 32})
        self.assertEqual(recover("other").status_code, 404)
        self.assertEqual(recover("project").json()["collection"], "saved")
        self.assertEqual(recover("project").json()["collection"], "saved")
        self.assertEqual(sum(req.method == "POST" for req in self.requests), 1)
        self.assertEqual(sum(req.url.host == "output.example" for req in self.requests), 2)

    def test_quote_without_reservation(self):
        value = {k: v for k, v in self.body.items() if k not in {"operation_id", "task_id"}}
        result = self.http.post("/v1/calls/preflight", headers=self.headers, json=value)
        self.assertEqual(result.json()["estimate_usd"], "0.25")
        self.assertFalse(result.json()["reserved"])
        with self.base.service.calls.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM channel_calls").fetchone()[0], 0)
        self.assertEqual(self.requests, [])

    def test_no_price(self):
        for field in ("price_ceiling", "budget_limit"):
            rejected = self.submit(**{field: 0.1})
            self.assertEqual(rejected.status_code, 422)
            self.assertEqual(rejected.json()["field"], field)
        self.assertFalse(self.requests)
        value = {k: v for k, v in self.body.items() if k not in {"operation_id", "task_id"}}
        value["parameters"] = params() | dict(duration_seconds=8)
        quote = self.http.post("/v1/calls/preflight", headers=self.headers, json=value)
        self.assertIsNone(quote.json()["estimate_usd"])
        self.assertFalse(self.requests)
        result = self.submit(parameters=value["parameters"])
        self.assertIsNone(result.json()["estimate_usd"])
        self.assertEqual(len(self.requests), 1)
