output "cluster_name" { value = aws_ecs_cluster.main.name }
output "service_name" { value = aws_ecs_service.app.name }
output "task_role_arn" { value = aws_iam_role.task.arn }
output "log_group_name" { value = aws_cloudwatch_log_group.app.name }
output "task_definition_arn" { value = aws_ecs_task_definition.app.arn }

output "cluster_arn" { value = aws_ecs_cluster.main.arn }

output "container_name" {
  description = "Name of the app container, needed to override its command."
  value       = var.app_name
}

output "task_definition_family_arn" {
  description = <<-EOT
    Task definition ARN without the revision suffix, so a scheduled run always
    picks up the latest revision. The versioned ARN would pin the schedule to
    whichever image was current when it was created, and the daily job would go
    on running that image after every subsequent deploy.
  EOT
  value       = aws_ecs_task_definition.app.arn_without_revision
}

output "execution_role_arn" {
  description = "Pulls the image and writes logs; passed to the task alongside the task role."
  value       = aws_iam_role.execution.arn
}
