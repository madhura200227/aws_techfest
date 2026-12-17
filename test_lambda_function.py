import http.client
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

from local_server import LocalClientError, load_lambda_with_local_db, make_handler


class LambdaURLShortenerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.NamedTemporaryFile(delete=False, suffix=".json")
        self.tmp.close()
        os.unlink(self.tmp.name)
        self.lf, self.table = load_lambda_with_local_db(db_path=self.tmp.name)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.lf))
        self.port = self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        if os.path.exists(self.tmp.name):
            os.unlink(self.tmp.name)

    def _request(self, method: str, path: str, body: dict | str | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        headers = {}
        payload = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            payload = json.dumps(body) if isinstance(body, dict) else body
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8")
        hdrs = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, hdrs, raw

    def test_home_ui_and_favicon(self):
        status, hdrs, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", hdrs.get("content-type", ""))
        self.assertIn("Serverless URL Shortener", body)

        fav_status, _, _ = self._request("GET", "/favicon.ico")
        self.assertEqual(fav_status, 204)

    def test_shorten_redirect_and_click_stats(self):
        target = "https://techfest.org/competitions/aws-build-zone"
        status, _, raw = self._request("POST", "/shorten", {"url": target})
        self.assertEqual(status, 201)
        data = json.loads(raw)
        code = data["code"]
        self.assertEqual(len(code), 6)
        self.assertEqual(data["long_url"], target)
        self.assertTrue(data["short_url"].endswith(f"/{code}"))

        # Initial stats should be 0 clicks
        s_status, _, s_raw = self._request("GET", f"/stats/{code}")
        self.assertEqual(s_status, 200)
        self.assertEqual(json.loads(s_raw)["clicks"], 0)

        # Two redirects should both return 301 with no-store and increment clicks
        for expected_clicks in (1, 2):
            r_status, r_hdrs, _ = self._request("GET", f"/{code}")
            self.assertEqual(r_status, 301)
            self.assertEqual(r_hdrs.get("location"), target)
            self.assertIn("no-store", r_hdrs.get("cache-control", ""))

            s_status, _, s_raw = self._request("GET", f"/stats/{code}")
            self.assertEqual(s_status, 200)
            self.assertEqual(json.loads(s_raw)["clicks"], expected_clicks)

    def test_custom_code_and_conflict(self):
        status, _, raw = self._request(
            "POST", "/shorten", {"url": "https://techfest.org/", "custom_code": "fest26"}
        )
        self.assertEqual(status, 201)
        self.assertEqual(json.loads(raw)["code"], "fest26")

        dup_status, _, _ = self._request(
            "POST", "/shorten", {"url": "https://aws.amazon.com/", "custom_code": "fest26"}
        )
        self.assertEqual(dup_status, 409)

        bad_custom, _, _ = self._request(
            "POST", "/shorten", {"url": "https://aws.amazon.com/", "custom_code": "stats"}
        )
        self.assertEqual(bad_custom, 400)

    def test_unknown_codes_return_404(self):
        status, _, _ = self._request("GET", "/noSuch1")
        self.assertEqual(status, 404)

        stats_status, _, _ = self._request("GET", "/stats/noSuch1")
        self.assertEqual(stats_status, 404)

        nested_status, _, _ = self._request("GET", "/a/b/c")
        self.assertEqual(nested_status, 404)

    def test_invalid_urls_return_400(self):
        invalid_urls = [
            "",
            "not-a-url",
            "ftp://example.com/file",
            "javascript:alert(1)",
            "http://",
            "http://nodot",
            "https://example.com/with space",
        ]
        for bad in invalid_urls:
            status, _, _ = self._request("POST", "/shorten", {"url": bad})
            self.assertEqual(status, 400, f"Expected 400 for URL: {bad!r}")

        bad_json_status, _, _ = self._request("POST", "/shorten", "not-json")
        self.assertEqual(bad_json_status, 400)

        missing_url_status, _, _ = self._request("POST", "/shorten", {"link": "https://techfest.org/"})
        self.assertEqual(missing_url_status, 400)

    def test_collision_retry(self):
        orig_put = self.table.put_item
        attempts = {"count": 0}

        def flaky_put(**kwargs):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise LocalClientError("ConditionalCheckFailedException", "Simulated collision")
            return orig_put(**kwargs)

        self.table.put_item = flaky_put
        status, _, _ = self._request("POST", "/shorten", {"url": "https://techfest.org/"})
        self.assertEqual(status, 201)
        self.assertEqual(attempts["count"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
