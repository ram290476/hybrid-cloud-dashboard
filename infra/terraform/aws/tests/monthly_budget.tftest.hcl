# Plan-time checks for the monthly AWS cost budget. mock_provider keeps this
# off real AWS credentials. terraform validate does not evaluate these asserts.
#
# Run: terraform init -backend=false && terraform test

mock_provider "aws" {
  mock_data "aws_iam_policy_document" {
    defaults = { json = "{\"Version\":\"2012-10-17\",\"Statement\":[]}" }
  }
}

run "default_budget_is_15_usd_without_notifications" {
  command = plan

  assert {
    condition = (
      aws_budgets_budget.monthly.budget_type == "COST"
      && aws_budgets_budget.monthly.limit_amount == "15"
      && aws_budgets_budget.monthly.limit_unit == "USD"
      && aws_budgets_budget.monthly.time_unit == "MONTHLY"
      && length(aws_budgets_budget.monthly.notification) == 0
    )
    error_message = "Default monthly budget must be 15 USD COST with no notifications when budget_emails is empty."
  }
}

run "notifications_when_recipients_are_set" {
  command = plan

  variables {
    budget_emails = ["budget@example.com"]
  }

  assert {
    condition = (
      aws_budgets_budget.monthly.limit_amount == "15"
      && length(aws_budgets_budget.monthly.notification) == 2
      && length([
        for note in aws_budgets_budget.monthly.notification : note
        if note.comparison_operator == "GREATER_THAN"
        && note.threshold_type == "PERCENTAGE"
        && note.notification_type == "ACTUAL"
        && note.threshold == 80
      ]) == 1
      && length([
        for note in aws_budgets_budget.monthly.notification : note
        if note.comparison_operator == "GREATER_THAN"
        && note.threshold_type == "PERCENTAGE"
        && note.notification_type == "FORECASTED"
        && note.threshold == 100
      ]) == 1
    )
    error_message = "Monthly budget must email at 80% actual and 100% forecasted when budget_emails is set."
  }
}

run "limit_follows_monthly_budget_usd" {
  command = plan

  variables {
    monthly_budget_usd = 20
    budget_emails      = ["budget@example.com"]
  }

  assert {
    condition     = aws_budgets_budget.monthly.limit_amount == "20"
    error_message = "monthly_budget_usd must set the budget limit."
  }
}
