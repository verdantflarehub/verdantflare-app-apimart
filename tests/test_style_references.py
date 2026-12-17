import base64
import io
import unittest
import httpx
from PIL import Image
from apimart_channel.execution import Execution, payload, attach_style_urls, UpstreamGenerationFailed


class StyleReferences(unittest.TestCase):
    def test_weighted_styled_request(self):
        stream = io.BytesIO()
        Image.new("RGB", (32, 32)).save(stream, format="PNG")
        data = base64.b64encode(stream.getvalue()).decode()
        value = payload(dict(prompt="cloud", action="generate", sw=100, style_images=[
            dict(mime_type="image/png", data=data, weight=w) for w in (30, 50)]))
        path, args = Execution.request(None, value, "midjourney-v8.2")
        self.assertTrue(path.endswith("imagine"))
        body = args["json"]
        called = []
        def upload(req):
            self.assertEqual(req.url.path, "/v1/uploads/images")
            self.assertIn(stream.getvalue(), req.content)
            called.append(req.url.path)
            return httpx.Response(200, json={"url": "https://example.org/" + str(len(called))})
        with httpx.Client(transport=httpx.MockTransport(upload)) as client:
            attach_style_urls(client, "https://example.org/v1", {}, value, body)
        self.assertEqual(body["sref"], ["https://example.org/1::30", "https://example.org/2::50"])
        self.assertEqual(body["sw"], 100)
        self.assertNotIn("image_urls", body)
        with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(400))) as client:
            with self.assertRaises(UpstreamGenerationFailed):
                attach_style_urls(client, "https://example.org/v1", {}, value, body)
