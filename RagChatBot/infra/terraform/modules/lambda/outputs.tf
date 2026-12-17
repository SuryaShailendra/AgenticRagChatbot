output "function_name" { value = aws_lambda_function.jira_tool.function_name }
output "function_arn" { value = aws_lambda_function.jira_tool.arn }
output "log_group_name" { value = aws_cloudwatch_log_group.lambda.name }
