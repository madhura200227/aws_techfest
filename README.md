# Serverless URL Shortener — AWS Build Zone @ IIT Bombay Techfest 2026

A serverless URL shortener built with **AWS Lambda**, **Lambda Function URL**, and **Amazon DynamoDB (On-Demand)**.

## Features
- **Shorten URLs (`POST /shorten` or `POST /`)**: Generates a random 6-character alphanumeric code (or accepts an optional `custom_code`) and stores it in DynamoDB with collision protection (`ConditionExpression="attribute_not_exists(code)"`).
- **Browser Redirect (`GET /<code>`)**: Returns HTTP `301` with `Location` header and `Cache-Control: no-store` so repeated browser clicks still increment stats.
- **Validation & Errors**:
  - Unknown short codes return `404`.
  - Invalid URLs (non-`http`/`https`, missing host, malformed JSON) return `400`.
- **Stretch Goal — Click Counter (`GET /stats/<code>`)**: Uses an atomic DynamoDB `update_item` expression (`if_not_exists(clicks, :zero) + :one`) to track clicks safely under concurrency.
- **Built-in Web UI (`GET /`)**: Dark-mode web interface served directly from the Lambda Function URL.

## Architecture
```text
Browser / curl
      │
      ▼
Lambda Function URL (Auth: NONE)
      │
      ▼
AWS Lambda (Python 3.12 - lambda_function.py)
      │  PutItem / GetItem / atomic UpdateItem
      ▼
Amazon DynamoDB (url-shortener, PAY_PER_REQUEST)
```

## Quick Local Run & Test (Zero AWS / Extra Dependencies)
Run the automated test suite:
```powershell
python test_lambda_function.py
```

Start the local prototype server (uses the exact `lambda_function.py` handler with a local JSON-backed DynamoDB emulator):
```powershell
python local_server.py
```
Then open `http://127.0.0.1:8000` in your browser.

## Deploy to AWS
### Option A: Automated PowerShell Script (Requires AWS CLI)
```powershell
.\deploy.ps1 -Region ap-south-1
```

### Option B: AWS Console
1. **DynamoDB**: Create table `url-shortener` with Partition key `code` (`String`) and **On-demand** capacity.
2. **IAM**: Create Lambda execution role `url-shortener-lambda-role` and attach an inline policy from `iam_policy.json` (replace `<REGION>` and `<ACCOUNT_ID>`).
3. **Lambda**: Create Python 3.12 function `url-shortener` with `url-shortener-lambda-role`, paste `lambda_function.py`, set env var `TABLE_NAME=url-shortener`, and click **Deploy**.
4. **Function URL**: Enable Function URL with Auth type `NONE`.

## Least-Privilege IAM Policy
See [`iam_policy.json`](iam_policy.json) — grants only `dynamodb:PutItem`, `dynamodb:GetItem`, `dynamodb:UpdateItem` on the `url-shortener` table ARN and CloudWatch Logs permissions for `/aws/lambda/url-shortener:*`.

## Verification Commands
```powershell
$BASE = "https://<your-id>.lambda-url.ap-south-1.on.aws"

# Create short link (201)
$res = Invoke-RestMethod -Method Post -Uri "$BASE/shorten" -ContentType "application/json" -Body '{"url":"https://techfest.org/"}'

# Verify 301 redirect
curl.exe -i "$BASE/$($res.code)"

# Verify click counter (Stretch Goal)
Invoke-RestMethod -Method Get -Uri "$BASE/stats/$($res.code)"

# Verify 404 on unknown code
curl.exe -i "$BASE/zzzzzz"

# Verify 400 on invalid URL
curl.exe -i -X POST "$BASE/shorten" -H "Content-Type: application/json" -d '{\"url\":\"not-a-url\"}'
```

## Cleanup
Run [`cleanup.ps1`](cleanup.ps1) or execute:
```powershell
aws lambda delete-function-url-config --function-name url-shortener
aws lambda delete-function --function-name url-shortener
aws dynamodb delete-table --table-name url-shortener
aws iam delete-role-policy --role-name url-shortener-lambda-role --policy-name url-shortener-least-privilege
aws iam delete-role --role-name url-shortener-lambda-role
```
