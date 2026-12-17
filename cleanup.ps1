param(
    [string]$Region = "ap-south-1",
    [string]$TableName = "url-shortener",
    [string]$FunctionName = "url-shortener",
    [string]$RoleName = "url-shortener-lambda-role"
)

Write-Host "Cleaning up AWS resources in $Region..." -ForegroundColor Yellow

aws lambda delete-function-url-config --region $Region --function-name $FunctionName 2>$null
aws lambda delete-function --region $Region --function-name $FunctionName 2>$null
aws dynamodb delete-table --region $Region --table-name $TableName 2>$null
aws iam delete-role-policy --role-name $RoleName --policy-name "url-shortener-least-privilege" 2>$null
aws iam delete-role --role-name $RoleName 2>$null

Write-Host "Cleanup commands completed." -ForegroundColor Green
