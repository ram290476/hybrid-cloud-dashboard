output "function_name" {
  value = module.python_lambda.function_name
}

output "function_version" {
  value = module.python_lambda.function_version
}

output "blue_alias_arn" {
  value = module.python_lambda.blue_alias_arn
}

output "green_alias_arn" {
  value = module.python_lambda.green_alias_arn
}

output "blue_function_url" {
  description = "HTTPS endpoint for the blue alias. The facade aws-python backend uses this URL, or green_function_url, for the active color."
  value       = module.python_lambda.blue_function_url
}

output "green_function_url" {
  description = "HTTPS endpoint for the green alias."
  value       = module.python_lambda.green_function_url
}

output "monthly_budget" {
  description = "Monthly AWS Budgets cost cap and whether email notifications are attached."
  value = {
    name               = aws_budgets_budget.monthly.name
    budget_type        = aws_budgets_budget.monthly.budget_type
    limit_amount       = aws_budgets_budget.monthly.limit_amount
    limit_unit         = aws_budgets_budget.monthly.limit_unit
    time_unit          = aws_budgets_budget.monthly.time_unit
    notification_count = length(aws_budgets_budget.monthly.notification)
  }
}
