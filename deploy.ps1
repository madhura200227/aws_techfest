param(
    [string]$Region = "ap-south-1",
    [string]$TableName = "url-shortener",
    [string]$FunctionName = "url-shortener",
    [string]$RoleName = "url-shortener-lambda-role"
)

$ErrorActionPreference = "Stop"

$AccountId = aws sts get-caller-identity --query Account --output text
if (-not $AccountId) { throw "AWS CLI is not configured. Run 'aws configure' first." }

Write-Host "Deploying to Account: $AccountId in Region: $Region" -ForegroundColor Cyan

# 1. Create DynamoDB Table (On-Demand)
$existingTable = aws dynamodb list-tables --region $Region --query "TableNames[?@=='$TableName']" --output text
if (-not $existingTable) {
    Write-Host "Creating DynamoDB table '$TableName' (PAY_PER_REQUEST)..."
    aws dynamodb create-table `
        --region $Region `
        --table-name $TableName `
        --attribute-definitions AttributeName=code,AttributeType=S `
        --key-schema AttributeName=code,KeyType=HASH `
        --billing-mode PAY_PER_REQUEST | Out-Null
    aws dynamodb wait table-exists --region $Region --table-name $TableName
} else {
    Write-Host "DynamoDB table '$TableName' already exists."
}

# 2. Create Least-Privilege IAM Role
$trustPolicy = @{
    Version = "2012-10-17"
    Statement = @(
        @{
            Effect = "Allow"
            Principal = @{ Service = "lambda.amazonaws.com" }
            Action = "sts:AssumeRole"
        }
    )
} | ConvertTo-Json -Depth 5

$trustFile = Join-Path $PSScriptRoot "trust-policy.json"
$trustPolicy | Set-Content -Path $trustFile -Encoding utf8

$roleArn = aws iam get-role --role-name $RoleName --query Role.Arn --output text 2>$null
if (-not $roleArn) {
    Write-Host "Creating IAM role '$RoleName'..."
    $roleArn = aws iam create-role `
        --role-name $RoleName `
        --assume-role-policy-document "file://$trustFile" `
        --query Role.Arn --output text
    Start-Sleep -Seconds 8
}

$policyTemplate = Get-Content (Join-Path $PSScriptRoot "iam_policy.json") -Raw
$resolvedPolicy = $policyTemplate.Replace("<REGION>", $Region).Replace("<ACCOUNT_ID>", $AccountId).Replace("table/url-shortener", "table/$TableName").Replace("lambda/url-shortener:*", "lambda/$FunctionName`:*")
$resolvedFile = Join-Path $PSScriptRoot "resolved-policy.json"
$resolvedPolicy | Set-Content -Path $resolvedFile -Encoding utf8

Write-Host "Attaching least-privilege inline policy..."
aws iam put-role-policy `
    --role-name $RoleName `
    --policy-name "url-shortener-least-privilege" `
    --policy-document "file://$resolvedFile" | Out-Null

# 3. Package & Deploy Lambda
$zipPath = Join-Path $PSScriptRoot "function.zip"
if (Test-Path $zipPath) { Remove-Item $zipPath -Force }
Compress-Archive -Path (Join-Path $PSScriptRoot "lambda_function.py") -DestinationPath $zipPath

$fnExists = aws lambda get-function --region $Region --function-name $FunctionName 2>$null
if (-not $fnExists) {
    Write-Host "Creating Lambda function '$FunctionName'..."
    aws lambda create-function `
        --region $Region `
        --function-name $FunctionName `
        --runtime python3.12 `
        --handler lambda_function.lambda_handler `
        --role $roleArn `
        --zip-file "fileb://$zipPath" `
        --environment "Variables={TABLE_NAME=$TableName}" | Out-Null
    aws lambda wait function-active-v2 --region $Region --function-name $FunctionName
} else {
    Write-Host "Updating Lambda function code..."
    aws lambda update-function-code `
        --region $Region `
        --function-name $FunctionName `
        --zip-file "fileb://$zipPath" | Out-Null
    aws lambda wait function-updated-v2 --region $Region --function-name $FunctionName
    aws lambda update-function-configuration `
        --region $Region `
        --function-name $FunctionName `
        --environment "Variables={TABLE_NAME=$TableName}" | Out-Null
}

# 4. Create Public Function URL
$fnUrl = aws lambda get-function-url-config --region $Region --function-name $FunctionName --query FunctionUrl --output text 2>$null
if (-not $fnUrl) {
    Write-Host "Creating public Function URL..."
    $fnUrl = aws lambda create-function-url-config `
        --region $Region `
        --function-name $FunctionName `
        --auth-type NONE `
        --query FunctionUrl --output text
    aws lambda add-permission `
        --region $Region `
        --function-name $FunctionName `
        --statement-id FunctionURLAllowPublicAccess `
        --action lambda:InvokeFunctionUrl `
        --principal "*" `
        --function-url-auth-type NONE | Out-Null
}

Remove-Item $trustFile, $resolvedFile, $zipPath -ErrorAction SilentlyContinue

Write-Host "`nDeployment Complete!" -ForegroundColor Green
Write-Host "Function URL: $fnUrl" -ForegroundColor Yellow
