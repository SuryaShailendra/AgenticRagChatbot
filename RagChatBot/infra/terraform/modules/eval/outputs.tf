output "results_bucket" { value = aws_s3_bucket.results.id }
output "task_definition_arn" {
  # Unversioned: a run-task should pick up the latest revision.
  value = aws_ecs_task_definition.eval.arn_without_revision
}
output "task_definition_family" { value = aws_ecs_task_definition.eval.family }
