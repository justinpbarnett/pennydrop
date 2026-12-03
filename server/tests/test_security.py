from __future__ import annotations

import unittest
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.testclient import TestClient

from pennydrop.app import _SecurityHeadersMiddleware, create_app
from pennydrop.settings import load_settings
from pennydrop.tracer import Tracer


class TracerSecurityTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        settings = load_settings(Path(__file__).resolve().parents[2] / "config.toml")
        cls.tracer = Tracer(settings)

    async def test_blocks_forbidden_imports(self) -> None:
        for module in ("os", "subprocess", "sys"):
            with self.subTest(module=module):
                source = f"import {module}\ndef run(x):\n    return x\n"
                trace = await self.tracer.trace_source(source, "run", 1)
                self.assertIsNotNone(trace.error)
                self.assertIn("ImportError", trace.error)
                self.assertIn("not allowed", trace.error)

    async def test_blocks_relative_and_private_imports(self) -> None:
        cases = (
            "from . import helper\ndef run(x):\n    return x\n",
            "from math import _private\ndef run(x):\n    return x\n",
        )
        for source in cases:
            with self.subTest(source=source.splitlines()[0]):
                trace = await self.tracer.trace_source(source, "run", 1)
                self.assertIsNotNone(trace.error)
                self.assertIn("ImportError", trace.error)

    async def test_blocks_dunder_attribute_escapes(self) -> None:
        cases = {
            "__subclasses__": "def run(x):\n    return object.__subclasses__()\n",
            "__globals__": "def run(x):\n    return run.__globals__\n",
            "__builtins__": "def run(x):\n    return run.__builtins__\n",
            "__class__": "def run(x):\n    return x.__class__\n",
        }
        for attr, source in cases.items():
            with self.subTest(attr=attr):
                trace = await self.tracer.trace_source(source, "run", 1)
                self.assertIsNotNone(trace.error)
                self.assertIn("PermissionError", trace.error)
                self.assertIn(attr, trace.error)

    async def test_blocks_unsafe_builtins(self) -> None:
        for expr in ("open('/etc/passwd')", "eval('1+1')", "exec('a=1')", "getattr(object, '__subclasses__')"):
            with self.subTest(expr=expr):
                source = f"def run(x):\n    return {expr}\n"
                trace = await self.tracer.trace_source(source, "run", 1)
                self.assertIsNotNone(trace.error)
                self.assertIn("NameError", trace.error)

    async def test_allows_legitimate_math_and_algorithms(self) -> None:
        math_source = (
            "import math\n"
            "from collections import deque\n"
            "def solve(nums):\n"
            "    q = deque(nums)\n"
            "    total = 0\n"
            "    while q:\n"
            "        total += q.popleft()\n"
            "    return int(math.sqrt(total))\n"
        )
        trace = await self.tracer.trace_source(math_source, "solve", [1, 3, 5, 7])
        self.assertIsNone(trace.error)
        self.assertEqual(trace.result, 4)

        sorted_trace = await self.tracer.trace_named("bubble_sort", [4, 1, 3, 2])
        self.assertIsNone(sorted_trace.error)
        self.assertEqual(sorted_trace.finals, [[1, 2, 3, 4]])
        self.assertGreater(sorted_trace.counters.comparisons, 0)
        self.assertGreater(sorted_trace.counters.swaps, 0)


class SecurityHeadersMiddlewareTests(unittest.TestCase):
    def test_sets_security_headers_without_breaking_responses(self) -> None:
        app = FastAPI()
        app.add_middleware(_SecurityHeadersMiddleware)

        @app.get("/ok")
        async def ok():
            return {"status": "ok"}

        @app.get("/custom")
        async def custom():
            return JSONResponse({"ok": True}, headers={"X-Frame-Options": "SAMEORIGIN"})

        @app.get("/stream")
        async def stream():
            async def chunks():
                yield "data: hello\n\n"
                yield "data: world\n\n"

            return StreamingResponse(chunks(), media_type="text/event-stream")

        with TestClient(app) as client:
            ok_resp = client.get("/ok")
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(ok_resp.json(), {"status": "ok"})
            self.assertEqual(ok_resp.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(ok_resp.headers.get("x-frame-options"), "DENY")
            self.assertEqual(ok_resp.headers.get("referrer-policy"), "no-referrer")

            not_found = client.get("/missing")
            self.assertEqual(not_found.status_code, 404)
            self.assertEqual(not_found.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(not_found.headers.get("x-frame-options"), "DENY")
            self.assertEqual(not_found.headers.get("referrer-policy"), "no-referrer")

            stream_resp = client.get("/stream")
            self.assertEqual(stream_resp.status_code, 200)
            self.assertEqual(stream_resp.text, "data: hello\n\ndata: world\n\n")
            self.assertEqual(stream_resp.headers.get("x-content-type-options"), "nosniff")
            self.assertEqual(stream_resp.headers.get("x-frame-options"), "DENY")
            self.assertEqual(stream_resp.headers.get("referrer-policy"), "no-referrer")

            custom_resp = client.get("/custom")
            self.assertEqual(custom_resp.status_code, 200)
            self.assertEqual(custom_resp.headers.get("x-frame-options"), "SAMEORIGIN")
            self.assertEqual(custom_resp.headers.get("x-content-type-options"), "nosniff")

    def test_create_app_installs_security_headers_middleware(self) -> None:
        settings = load_settings(Path(__file__).resolve().parents[2] / "config.toml")
        stub_services = SimpleNamespace(settings=settings)
        app = create_app(stub_services)  # type: ignore[arg-type]
        middleware_classes = [entry.cls for entry in app.user_middleware]
        self.assertIn(_SecurityHeadersMiddleware, middleware_classes)


if __name__ == "__main__":
    unittest.main()
