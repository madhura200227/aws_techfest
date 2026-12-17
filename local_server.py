"""Local development server for testing lambda_function.py without AWS/boto3 installed."""

import json
import os
import sys
import threading
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse


class LocalClientError(Exception):
    def __init__(self, code: str, message: str = ""):
        super().__init__(message or code)
        self.response = {"Error": {"Code": code, "Message": message}}


class LocalDynamoDBTable:
    """Thread-safe JSON-backed DynamoDB table subset for local testing."""

    def __init__(self, db_path: str = ".local_db.json"):
        self.db_path = db_path
        self._lock = threading.Lock()
        self._data: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if os.path.exists(self.db_path):
            with open(self.db_path, "r", encoding="utf-8") as f:
                self._data = json.load(f)

    def _save(self) -> None:
        with open(self.db_path, "w", encoding="utf-8") as f:
            json.dump(self._data, f, indent=2)

    def put_item(self, Item: dict, ConditionExpression: str | None = None) -> dict:
        key = Item["code"]
        with self._lock:
            if ConditionExpression == "attribute_not_exists(code)" and key in self._data:
                raise LocalClientError("ConditionalCheckFailedException", "Code exists")
            self._data[key] = dict(Item)
            self._save()
        return {"ResponseMetadata": {"HTTPStatusCode": 200}}

    def get_item(self, Key: dict) -> dict:
        key = Key["code"]
        with self._lock:
            item = self._data.get(key)
            return {"Item": dict(item)} if item else {}

    def update_item(
        self,
        Key: dict,
        UpdateExpression: str,
        ConditionExpression: str | None = None,
        ExpressionAttributeValues: dict | None = None,
        ReturnValues: str = "ALL_NEW",
    ) -> dict:
        key = Key["code"]
        with self._lock:
            if ConditionExpression == "attribute_exists(code)" and key not in self._data:
                raise LocalClientError("ConditionalCheckFailedException", "Code missing")
            item = self._data[key]
            inc = (ExpressionAttributeValues or {}).get(":one", 1)
            item["clicks"] = int(item.get("clicks", 0)) + int(inc)
            self._save()
            return {"Attributes": dict(item)}


def load_lambda_with_local_db(db_path: str = ".local_db.json"):
    """Inject lightweight boto3 stub and import lambda_function."""
    table = LocalDynamoDBTable(db_path=db_path)

    boto3_mod = types.ModuleType("boto3")
    boto3_mod.resource = lambda *a, **k: types.SimpleNamespace(Table=lambda name: table)

    botocore_mod = types.ModuleType("botocore")
    botocore_exc = types.ModuleType("botocore.exceptions")
    botocore_exc.ClientError = LocalClientError

    sys.modules["boto3"] = boto3_mod
    sys.modules["botocore"] = botocore_mod
    sys.modules["botocore.exceptions"] = botocore_exc

    if "lambda_function" in sys.modules:
        del sys.modules["lambda_function"]
    import lambda_function  # noqa: E402

    return lambda_function, table


def make_handler(lambda_mod):
    class LambdaURLHandler(BaseHTTPRequestHandler):
        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or "0")
            body = self.rfile.read(length).decode("utf-8") if length > 0 else ""

            headers = {k.lower(): v for k, v in self.headers.items()}
            headers.setdefault("host", f"127.0.0.1:{self.server.server_port}")
            headers.setdefault("x-forwarded-proto", "http")

            event = {
                "version": "2.0",
                "rawPath": parsed.path,
                "headers": headers,
                "body": body,
                "isBase64Encoded": False,
                "requestContext": {
                    "http": {"method": method, "path": parsed.path},
                    "domainName": headers["host"],
                },
            }
            resp = lambda_mod.lambda_handler(event, None)
            self.send_response(resp.get("statusCode", 200))
            for k, v in (resp.get("headers") or {}).items():
                self.send_header(k, v)
            self.end_headers()
            out_body = resp.get("body") or ""
            if out_body:
                self.wfile.write(out_body.encode("utf-8"))

        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_OPTIONS(self):
            self._dispatch("OPTIONS")

        def log_message(self, format, *args):
            sys.stderr.write(f"[local] {self.address_string()} - {format % args}\n")

    return LambdaURLHandler


def main() -> None:
    port = int(os.environ.get("PORT", "8000"))
    lambda_mod, _ = load_lambda_with_local_db()
    server = ThreadingHTTPServer(("127.0.0.1", port), make_handler(lambda_mod))
    print(f"Serving local URL shortener at http://127.0.0.1:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down...")
        server.server_close()


if __name__ == "__main__":
    main()
