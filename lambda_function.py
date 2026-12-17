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
  <title>Serverless URL Shortener — Executive Link Studio</title>
  <style>
    :root {
      --bg: #faf7f4; --card: #ffffff; --surface: #fdfbfa;
      --ink: #191018; --muted: #6b5d66; --border: #e7ddd6;
      --accent: #9d174d; --accent-hover: #831843; --gold: #b4833e;
      --ok-bg: #f3faf6; --ok-border: #b7e1c9; --ok-ink: #14532d;
      --err-bg: #fef2f2; --err-border: #fecaca; --err-ink: #991b1b;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
      color: var(--ink); padding: 24px 16px;
      background:
        radial-gradient(circle at 12% 14%, rgba(157, 23, 77, 0.07), transparent 42%),
        radial-gradient(circle at 88% 82%, rgba(180, 131, 62, 0.09), transparent 44%),
        var(--bg);
    }
    .shell { width: 100%; max-width: 680px; }
    .card {
      background: var(--card); border: 1px solid var(--border); border-radius: 20px;
      padding: 34px; box-shadow: 0 24px 60px rgba(25, 16, 24, 0.08);
    }
    .topbar {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
      gap: 10px; padding-bottom: 18px; margin-bottom: 22px; border-bottom: 1px solid var(--border);
    }
    .eyebrow {
      font-size: 0.72rem; font-weight: 700; letter-spacing: 0.12em;
      text-transform: uppercase; color: var(--accent);
    }
    .status-pill {
      display: inline-flex; align-items: center; gap: 6px; font-size: 0.72rem;
      font-weight: 600; letter-spacing: 0.06em; text-transform: uppercase;
      color: var(--gold); background: #fbf6ee; border: 1px solid #ead8be;
      padding: 4px 10px; border-radius: 999px;
    }
    .dot { width: 6px; height: 6px; border-radius: 50%; background: var(--accent); }
    h1 {
      margin: 0 0 8px; font-family: Georgia, "Times New Roman", serif;
      font-size: 2rem; font-weight: 700; letter-spacing: -0.02em; color: var(--ink);
    }
    .sub { margin: 0 0 26px; color: var(--muted); font-size: 0.95rem; line-height: 1.5; }
    .form-grid { display: grid; gap: 14px; }
    .field label {
      display: block; font-size: 0.72rem; font-weight: 700; letter-spacing: 0.09em;
      text-transform: uppercase; color: var(--muted); margin-bottom: 6px;
    }
    .input-row { display: flex; gap: 10px; }
    input {
      width: 100%; padding: 13px 15px; border-radius: 11px; border: 1px solid var(--border);
      background: var(--surface); color: var(--ink); font-size: 0.95rem; outline: none;
      transition: border-color .15s, box-shadow .15s;
    }
    input:focus {
      border-color: var(--accent);
      box-shadow: 0 0 0 3px rgba(157, 23, 77, 0.11);
      background: #fff;
    }
    button.primary {
      padding: 13px 22px; border: 0; border-radius: 11px; background: var(--accent);
      color: #fff; font-weight: 600; font-size: 0.93rem; letter-spacing: 0.01em;
      cursor: pointer; white-space: nowrap; transition: background .15s, transform .1s;
    }
    button.primary:hover { background: var(--accent-hover); }
    button.primary:active { transform: translateY(1px); }
    button.primary:disabled { opacity: 0.65; cursor: wait; }
    button.ghost {
      padding: 7px 12px; border-radius: 8px; background: #fff; color: var(--ink);
      border: 1px solid var(--border); font-size: 0.8rem; font-weight: 600; cursor: pointer;
    }
    button.ghost:hover { border-color: var(--accent); color: var(--accent); }
    .out {
      margin-top: 20px; padding: 16px 18px; border-radius: 12px; display: none; word-break: break-all;
    }
    .out.ok { background: var(--ok-bg); border: 1px solid var(--ok-border); color: var(--ok-ink); }
    .out.err { background: var(--err-bg); border: 1px solid var(--err-border); color: var(--err-ink); }
    .short-display {
      display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px;
    }
    .short-link {
      font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
      font-size: 0.98rem; font-weight: 700; color: var(--accent); text-decoration: none;
    }
    .short-link:hover { text-decoration: underline; }
    .actions { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 12px; }
    .meta { font-size: 0.8rem; color: var(--muted); font-family: ui-monospace, monospace; }
    .history { margin-top: 26px; padding-top: 20px; border-top: 1px solid var(--border); }
    .history-head {
      display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px;
    }
    .history-head h2 {
      margin: 0; font-size: 0.75rem; font-weight: 700; letter-spacing: 0.1em;
      text-transform: uppercase; color: var(--muted);
    }
    .hist-item {
      display: flex; justify-content: space-between; align-items: center; gap: 12px;
      padding: 11px 14px; border-radius: 11px; background: var(--surface);
      border: 1px solid var(--border); margin-bottom: 8px;
    }
    .hist-left { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 0.86rem; }
    .hist-code {
      font-family: ui-monospace, monospace; font-weight: 700; color: var(--accent);
      text-decoration: none; margin-right: 8px;
    }
    .hist-code:hover { text-decoration: underline; }
    .hist-url { color: var(--muted); }
    .hist-btns { display: flex; gap: 6px; flex-shrink: 0; }
    .foot {
      display: flex; justify-content: space-between; flex-wrap: wrap; gap: 8px;
      margin-top: 14px; padding: 0 6px; font-size: 0.76rem; color: var(--muted);
    }
    @media (max-width: 560px) {
      .card { padding: 24px 20px; }
      .input-row { flex-direction: column; }
      h1 { font-size: 1.65rem; }
    }
  </style>
</head>
<body>
  <main class="shell">
    <section class="card">
      <div class="topbar">
        <span class="eyebrow">AWS Build Zone &middot; IIT Bombay Techfest 2026</span>
        <span class="status-pill"><span class="dot"></span>Lead in Cloud</span>
      </div>
      <h1>Serverless URL Shortener</h1>
      <p class="sub">Executive-grade link routing &amp; live click telemetry. Engineered on AWS Lambda, Function URL, and DynamoDB On-Demand.</p>

      <div class="form-grid">
        <div class="field">
          <label for="urlInput">Destination URL</label>
          <div class="input-row">
            <input id="urlInput" type="url" placeholder="https://techfest.org/competitions/..." />
            <button id="shortenBtn" class="primary" onclick="shorten()">Shorten Link</button>
          </div>
        </div>
        <div class="field">
          <label for="customInput">Custom Slug (Optional)</label>
          <input id="customInput" type="text" placeholder="e.g. techwomen26 (leave blank for a random 6-char code)" />
        </div>
      </div>

      <div id="output" class="out"></div>

      <div id="historyWrap" class="history" style="display:none;">
        <div class="history-head">
          <h2>Link Ledger</h2>
          <button class="ghost" onclick="clearHistory()">Clear</button>
        </div>
        <div id="historyList"></div>
      </div>
    </section>
    <div class="foot">
      <span>Atomic DynamoDB Counter &middot; Least-Privilege IAM</span>
      <span>GET /&lt;code&gt; &rarr; 301 &middot; GET /stats/&lt;code&gt;</span>
    </div>
  </main>

  <script>
    const STORAGE_KEY = "tf_short_links_v1";

    ["urlInput", "customInput"].forEach(id => {
      document.getElementById(id).addEventListener("keydown", e => {
        if (e.key === "Enter") shorten();
      });
    });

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

    function clearHistory() {
      localStorage.removeItem(STORAGE_KEY);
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
        link.className = "hist-code";
        link.href = item.short_url;
        link.target = "_blank";
        link.textContent = "/" + item.code;
        const target = document.createElement("span");
        target.className = "hist-url";
        target.textContent = item.long_url;
        left.appendChild(link);
        left.appendChild(target);

        const btns = document.createElement("div");
        btns.className = "hist-btns";

        const copyBtn = document.createElement("button");
        copyBtn.className = "ghost";
        copyBtn.textContent = "Copy";
        copyBtn.onclick = async () => {
          await navigator.clipboard.writeText(item.short_url);
          copyBtn.textContent = "Copied";
          setTimeout(() => (copyBtn.textContent = "Copy"), 1200);
        };

        const statsBtn = document.createElement("button");
        statsBtn.className = "ghost";
        statsBtn.textContent = "Clicks";
        statsBtn.onclick = () => checkStats(item.code, statsBtn);

        btns.appendChild(copyBtn);
        btns.appendChild(statsBtn);
        row.appendChild(left);
        row.appendChild(btns);
        el.appendChild(row);
      });
    }

    async function shorten() {
      const btn = document.getElementById("shortenBtn");
      const out = document.getElementById("output");
      const url = document.getElementById("urlInput").value.trim();
      const custom_code = document.getElementById("customInput").value.trim();

      btn.disabled = true;
      btn.textContent = "Creating...";
      out.style.display = "block";
      out.className = "out ok";
      out.textContent = "Generating short link...";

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

        const top = document.createElement("div");
        top.className = "short-display";
        const a = document.createElement("a");
        a.className = "short-link";
        a.href = data.short_url;
        a.target = "_blank";
        a.textContent = data.short_url;
        top.appendChild(a);

        const actions = document.createElement("div");
        actions.className = "actions";

        const copyBtn = document.createElement("button");
        copyBtn.className = "ghost";
        copyBtn.textContent = "Copy Link";
        copyBtn.onclick = async () => {
          await navigator.clipboard.writeText(data.short_url);
          copyBtn.textContent = "Copied!";
          setTimeout(() => (copyBtn.textContent = "Copy Link"), 1500);
        };

        const statsBtn = document.createElement("button");
        statsBtn.className = "ghost";
        statsBtn.textContent = "Refresh Clicks";
        const countSpan = document.createElement("span");
        countSpan.className = "meta";
        countSpan.textContent = "code=" + data.code;
        statsBtn.onclick = async () => {
          const r = await fetch("/stats/" + encodeURIComponent(data.code));
          const s = await r.json();
          countSpan.textContent = r.ok ? `code=${data.code} | clicks=${s.clicks}` : "404 Not found";
        };

        actions.appendChild(copyBtn);
        actions.appendChild(statsBtn);
        actions.appendChild(countSpan);
        out.appendChild(top);
        out.appendChild(actions);

        saveHistory(data);
      } catch (e) {
        out.className = "out err";
        out.textContent = "Request failed: " + e.message;
      } finally {
        btn.disabled = false;
        btn.textContent = "Shorten Link";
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
