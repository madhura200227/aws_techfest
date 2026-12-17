import base64
import json
import os
import re
import secrets
import string
from datetime import datetime, timezone
from urllib.parse import urlparse

import boto3
from botocore.exceptions import ClientError

TABLE_NAME = os.environ.get("TABLE_NAME", "url-shortener")
CODE_LENGTH = 6
ALPHABET = string.ascii_letters + string.digits
CUSTOM_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{3,24}$")
RESERVED_CODES = {"shorten", "stats", "favicon.ico"}

dynamodb = boto3.resource("dynamodb")
table = dynamodb.Table(TABLE_NAME)


def _response(status_code: int, body, headers: dict | None = None) -> dict:
    base_headers = {
        "Content-Type": "application/json",
        "Access-Control-Allow-Origin": "*",
        "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type",
    }
    if headers:
        base_headers.update(headers)
    body_str = json.dumps(body) if isinstance(body, (dict, list)) else body
    return {
        "statusCode": status_code,
        "headers": base_headers,
        "body": body_str,
    }


def _is_valid_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    url = url.strip()
    if not url or len(url) > 2048 or any(ch.isspace() for ch in url):
        return False
    parsed = urlparse(url)
    host = parsed.hostname or ""
    valid_host = bool(host) and (
        host == "localhost"
        or ("." in host and not host.startswith(".") and not host.endswith("."))
    )
    return parsed.scheme in ("http", "https") and bool(parsed.netloc) and valid_host


def _generate_code(length: int = CODE_LENGTH) -> str:
    return "".join(secrets.choice(ALPHABET) for _ in range(length))


def _get_base_url(event: dict) -> str:
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    host = headers.get("host", "")
    proto = headers.get("x-forwarded-proto", "https")
    if host:
        return f"{proto}://{host}"
    domain = event.get("requestContext", {}).get("domainName", "")
    return f"https://{domain}" if domain else ""


def _parse_json_body(event: dict) -> dict | None:
    raw_body = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw_body = base64.b64decode(raw_body).decode("utf-8", errors="replace")
    if not raw_body:
        return None
    try:
        data = json.loads(raw_body)
        return data if isinstance(data, dict) else None
    except json.JSONDecodeError:
        return None


def _handle_shorten(event: dict) -> dict:
    payload = _parse_json_body(event)
    if not payload or "url" not in payload:
        return _response(400, {"error": "Request body must be JSON with a 'url' field."})

    long_url = payload["url"]
    if not isinstance(long_url, str):
        return _response(400, {"error": "'url' must be a string."})
    long_url = long_url.strip()

    if not _is_valid_url(long_url):
        return _response(
            400,
            {"error": "Invalid URL. Must start with http:// or https:// and have a valid host."},
        )

    custom_code = payload.get("custom_code")
    if custom_code is not None:
        if not isinstance(custom_code, str):
            return _response(400, {"error": "'custom_code' must be a string."})
        custom_code = custom_code.strip()
        if custom_code:
            if custom_code.lower() in RESERVED_CODES or not CUSTOM_CODE_RE.match(custom_code):
                return _response(
                    400,
                    {
                        "error": "Invalid custom_code. Use 3-24 characters (letters, digits, '-' or '_')."
                    },
                )
        else:
            custom_code = None

    created_at = datetime.now(timezone.utc).isoformat()
    base_url = _get_base_url(event)

    if custom_code:
        try:
            table.put_item(
                Item={
                    "code": custom_code,
                    "long_url": long_url,
                    "clicks": 0,
                    "created_at": created_at,
                },
                ConditionExpression="attribute_not_exists(code)",
            )
            return _response(
                201,
                {
                    "code": custom_code,
                    "short_url": f"{base_url}/{custom_code}" if base_url else f"/{custom_code}",
                    "long_url": long_url,
                    "stats_url": f"{base_url}/stats/{custom_code}" if base_url else f"/stats/{custom_code}",
                },
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return _response(409, {"error": f"Custom code '{custom_code}' is already in use."})
            raise

    for _ in range(5):
        code = _generate_code()
        if code.lower() in RESERVED_CODES:
            continue
        try:
            table.put_item(
                Item={
                    "code": code,
                    "long_url": long_url,
                    "clicks": 0,
                    "created_at": created_at,
                },
                ConditionExpression="attribute_not_exists(code)",
            )
            return _response(
                201,
                {
                    "code": code,
                    "short_url": f"{base_url}/{code}" if base_url else f"/{code}",
                    "long_url": long_url,
                    "stats_url": f"{base_url}/stats/{code}" if base_url else f"/stats/{code}",
                },
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                continue
            raise

    return _response(500, {"error": "Failed to generate a unique short code. Please retry."})


def _handle_stats(code: str) -> dict:
    if not code or "/" in code:
        return _response(404, {"error": "Short code not found."})

    resp = table.get_item(Key={"code": code})
    item = resp.get("Item")
    if not item:
        return _response(404, {"error": f"Short code '{code}' not found."})

    return _response(
        200,
        {
            "code": item["code"],
            "long_url": item["long_url"],
            "clicks": int(item.get("clicks", 0)),
            "created_at": item.get("created_at"),
        },
    )


def _handle_redirect(code: str) -> dict:
    if not code or "/" in code:
        return _response(404, {"error": "Short code not found."})

    try:
        resp = table.update_item(
            Key={"code": code},
            UpdateExpression="SET clicks = if_not_exists(clicks, :zero) + :one",
            ConditionExpression="attribute_exists(code)",
            ExpressionAttributeValues={":zero": 0, ":one": 1},
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return _response(404, {"error": f"Short code '{code}' not found."})
        raise

    long_url = resp["Attributes"]["long_url"]
    return {
        "statusCode": 301,
        "headers": {
            "Location": long_url,
            # Prevent browser caching of 301 so every click increments the counter
            "Cache-Control": "no-store, no-cache, must-revalidate",
        },
        "body": "",
    }


def _handle_home() -> dict:
    html = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Techfest Serverless URL Shortener</title>
  <style>
    :root {
      --bg: #090d16; --card: #111827; --surface: #0b1220;
      --accent: #f97316; --accent-2: #38bdf8; --ok: #22c55e;
      --err: #ef4444; --text: #f8fafc; --muted: #94a3b8; --border: #1f2937;
    }
    * { box-sizing: border-box; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; }
    body {
      margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
      background: radial-gradient(circle at top right, #1e1b4b 0%, var(--bg) 55%);
      color: var(--text); padding: 20px;
    }
    .card {
      width: 100%; max-width: 620px; background: var(--card); border-radius: 16px;
      padding: 28px; box-shadow: 0 24px 60px rgba(0, 0, 0, .55); border: 1px solid var(--border);
    }
    .badge {
      display: inline-block; font-size: 0.75rem; font-weight: 700; letter-spacing: .04em;
      padding: 4px 10px; border-radius: 999px; background: rgba(249, 115, 22, .15);
      color: #fb923c; border: 1px solid rgba(249, 115, 22, .35); margin-bottom: 10px;
    }
    h1 { margin: 0 0 6px; font-size: 1.6rem; }
    p.sub { margin: 0 0 22px; color: var(--muted); font-size: 0.92rem; }
    .stack { display: grid; gap: 10px; }
    .row { display: flex; gap: 10px; }
    input {
      flex: 1; padding: 12px 14px; border-radius: 10px; border: 1px solid #334155;
      background: var(--surface); color: var(--text); font-size: 0.95rem; outline: none;
    }
    input:focus { border-color: var(--accent-2); }
    button {
      padding: 12px 18px; border: 0; border-radius: 10px; background: var(--accent);
      color: #fff; font-weight: 600; cursor: pointer; transition: opacity .15s;
    }
    button:hover { opacity: .9; }
    button.sec { background: #1e293b; color: var(--text); border: 1px solid #334155; padding: 8px 12px; font-size: 0.82rem; }
    .out {
      margin-top: 18px; padding: 16px; border-radius: 12px; background: var(--surface);
      border: 1px solid #334155; display: none; word-break: break-all;
    }
    .out.err { border-color: var(--err); color: #fca5a5; }
    .out.ok { border-color: rgba(34, 197, 94, .45); }
    a { color: var(--accent-2); text-decoration: none; }
    a:hover { text-decoration: underline; }
    .actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 12px; }
    .pill { font-size: 0.82rem; color: var(--muted); }
    .history { margin-top: 22px; border-top: 1px solid var(--border); padding-top: 16px; }
    .history h2 { margin: 0 0 10px; font-size: 0.95rem; color: var(--muted); }
    .hist-item {
      display: flex; justify-content: space-between; align-items: center; gap: 10px;
      padding: 10px 12px; border-radius: 10px; background: var(--surface);
      border: 1px solid var(--border); margin-bottom: 8px; font-size: 0.86rem;
    }
    .hist-left { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    @media (max-width: 540px) { .row { flex-direction: column; } }
  </style>
</head>
<body>
  <div class="card">
    <span class="badge">AWS BUILD ZONE @ IIT BOMBAY TECHFEST 2026</span>
    <h1>Serverless URL Shortener</h1>
    <p class="sub">Powered by AWS Lambda + Function URL + DynamoDB (On-Demand)</p>
    <div class="stack">
      <div class="row">
        <input id="urlInput" type="url" placeholder="https://techfest.org/competitions/..." />
        <button onclick="shorten()">Shorten</button>
      </div>
      <input id="customInput" type="text" placeholder="Optional custom alias (e.g. fest26) - leave blank for random 6-char code" />
    </div>
    <div id="output" class="out"></div>
    <div id="historyWrap" class="history" style="display:none;">
      <h2>Recent Links (This Browser)</h2>
      <div id="historyList"></div>
    </div>
  </div>
  <script>
    const STORAGE_KEY = "tf_short_links_v1";

    function loadHistory() {
      try { return JSON.parse(localStorage.getItem(STORAGE_KEY) || "[]"); }
      catch { return []; }
    }

    function saveHistory(item) {
      const list = loadHistory().filter(x => x.code !== item.code);
      list.unshift(item);
      localStorage.setItem(STORAGE_KEY, JSON.stringify(list.slice(0, 6)));
      renderHistory();
    }

    function renderHistory() {
      const list = loadHistory();
      const wrap = document.getElementById("historyWrap");
      const el = document.getElementById("historyList");
      if (!list.length) { wrap.style.display = "none"; return; }
      wrap.style.display = "block";
      el.innerHTML = "";
      list.forEach(item => {
        const row = document.createElement("div");
        row.className = "hist-item";
        const left = document.createElement("div");
        left.className = "hist-left";
        const link = document.createElement("a");
        link.href = item.short_url;
        link.target = "_blank";
        link.textContent = "/" + item.code;
        const target = document.createElement("span");
        target.className = "pill";
        target.textContent = " -> " + item.long_url;
        left.appendChild(link);
        left.appendChild(target);

        const btn = document.createElement("button");
        btn.className = "sec";
        btn.textContent = "Stats";
        btn.onclick = () => checkStats(item.code, btn);
        row.appendChild(left);
        row.appendChild(btn);
        el.appendChild(row);
      });
    }

    async function shorten() {
      const out = document.getElementById("output");
      const url = document.getElementById("urlInput").value.trim();
      const custom_code = document.getElementById("customInput").value.trim();
      out.style.display = "block";
      out.className = "out";
      out.textContent = "Creating short link...";

      const payload = { url };
      if (custom_code) payload.custom_code = custom_code;

      try {
        const res = await fetch("/shorten", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (!res.ok) {
          out.className = "out err";
          out.textContent = "Error (" + res.status + "): " + (data.error || "Invalid request");
          return;
        }
        out.className = "out ok";
        out.innerHTML = "";

        const title = document.createElement("div");
        title.innerHTML = "<strong>Short URL:</strong> ";
        const a = document.createElement("a");
        a.href = data.short_url;
        a.target = "_blank";
        a.textContent = data.short_url;
        title.appendChild(a);

        const actions = document.createElement("div");
        actions.className = "actions";

        const copyBtn = document.createElement("button");
        copyBtn.className = "sec";
        copyBtn.textContent = "Copy Link";
        copyBtn.onclick = async () => {
          await navigator.clipboard.writeText(data.short_url);
          copyBtn.textContent = "Copied!";
          setTimeout(() => (copyBtn.textContent = "Copy Link"), 1500);
        };

        const statsBtn = document.createElement("button");
        statsBtn.className = "sec";
        statsBtn.textContent = "Check Clicks";
        const countSpan = document.createElement("span");
        countSpan.className = "pill";
        countSpan.textContent = "Code: " + data.code;
        statsBtn.onclick = async () => {
          const r = await fetch("/stats/" + encodeURIComponent(data.code));
          const s = await r.json();
          countSpan.textContent = r.ok ? `Code: ${data.code} • Clicks: ${s.clicks}` : "Not found";
        };

        actions.appendChild(copyBtn);
        actions.appendChild(statsBtn);
        actions.appendChild(countSpan);
        out.appendChild(title);
        out.appendChild(actions);

        saveHistory(data);
      } catch (e) {
        out.className = "out err";
        out.textContent = "Request failed: " + e.message;
      }
    }

    async function checkStats(code, btn) {
      const r = await fetch("/stats/" + encodeURIComponent(code));
      const s = await r.json();
      btn.textContent = r.ok ? `${s.clicks} clicks` : "404";
    }

    renderHistory();
  </script>
</body>
</html>"""
    return _response(200, html, {"Content-Type": "text/html; charset=utf-8"})


def lambda_handler(event, context):
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET").upper()
    raw_path = event.get("rawPath", "/") or "/"
    path = raw_path.rstrip("/") or "/"

    if method == "OPTIONS":
        return _response(204, "")

    if method == "GET" and path == "/":
        return _handle_home()

    if method == "GET" and path == "/favicon.ico":
        return {"statusCode": 204, "body": ""}

    if method == "POST" and path in ("/", "/shorten"):
        return _handle_shorten(event)

    if method == "GET" and path.startswith("/stats/"):
        code = path[len("/stats/"):]
        return _handle_stats(code)

    if method == "GET" and path.startswith("/"):
        code = path[1:]
        return _handle_redirect(code)

    return _response(404, {"error": "Route not found."})
