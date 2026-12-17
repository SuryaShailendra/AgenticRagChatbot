output "api_endpoint" {
  description = "Public base URL. Append /api/health, /api/chat, /api/search."
  value       = module.apigateway.api_endpoint
}

output "ecr_repository_url" {
  description = "Push the image here before the first deploy."
  value       = module.ecr.repository_url
}

output "frontend_url" {
  description = "Open this in a browser. Empty unless enable_frontend is true."
  value       = var.enable_frontend ? module.frontend[0].url : ""
}

output "frontend_bucket" {
  value = var.enable_frontend ? module.frontend[0].bucket_name : ""
}

output "frontend_distribution_id" {
  value = var.enable_frontend ? module.frontend[0].distribution_id : ""
}

output "cache_endpoint" {
  description = "ElastiCache host. Empty unless enable_cache is true. Not publicly reachable."
  value       = var.enable_cache ? module.cache[0].endpoint : ""
}

output "documents_bucket" {
  description = "Upload Confluence exports, claim files and policies here."
  value       = module.documents.bucket_name
}

output "document_sync_schedule" {
  description = "Name of the daily sync schedule. Empty unless enable_document_sync is true."
  value       = var.enable_document_sync ? module.scheduler[0].schedule_name : ""
}

output "document_sync_dlq" {
  description = "Runs that could not be started land here."
  value       = var.enable_document_sync ? module.scheduler[0].dlq_url : ""
}

output "sync_now_command" {
  description = "Run the document sync immediately instead of waiting for the schedule."
  value       = <<-EOT
    aws ecs run-task       --cluster ${module.ecs.cluster_name}       --task-definition ${module.ecs.task_definition_family_arn}       --launch-type FARGATE --region ${var.aws_region}       --network-configuration 'awsvpcConfiguration={subnets=[${join(",", module.network.private_subnet_ids)}],securityGroups=[${module.network.tasks_security_group_id}],assignPublicIp=DISABLED}'       --overrides '{"containerOverrides":[{"name":"${var.app_name}","command":["python","-m","app.cli","sync"]}]}'
  EOT
}

output "jira_lambda_name" {
  description = "Live Jira tool. Invoke directly to test it without the API."
  value       = module.jira_tool.function_name
}

output "ecs_cluster_name" { value = module.ecs.cluster_name }
output "ecs_service_name" { value = module.ecs.service_name }
output "log_group_name" { value = module.ecs.log_group_name }

output "alb_dns_name" {
  description = "Internal only; not reachable from outside the VPC."
  value       = module.alb.dns_name
}

output "opensearch_endpoint" {
  description = "Empty unless enable_opensearch is true."
  value       = var.enable_opensearch ? module.opensearch[0].collection_endpoint : ""
}

output "deploy_commands" {
  description = "Build, push and roll out a new image."
  value       = <<-EOT
    aws ecr get-login-password --region ${var.aws_region} \
      | docker login --username AWS --password-stdin ${module.ecr.repository_url}

    docker build --platform linux/amd64 -t ${module.ecr.repository_url}:${var.image_tag} ./backend
    docker push ${module.ecr.repository_url}:${var.image_tag}

    aws ecs update-service \
      --cluster ${module.ecs.cluster_name} \
      --service ${module.ecs.service_name} \
      --force-new-deployment --region ${var.aws_region}
  EOT
}

output "eval_results_bucket" {
  description = "Where RAGAS reports are written."
  value       = var.enable_eval ? module.eval[0].results_bucket : null
}

output "eval_run_command" {
  description = "Start an evaluation run."
  value = var.enable_eval ? join(" ", [
    "aws ecs run-task --cluster", module.ecs.cluster_name,
    "--task-definition", module.eval[0].task_definition_family,
    "--launch-type FARGATE --region", var.aws_region,
    "--network-configuration",
    "'awsvpcConfiguration={subnets=[${join(",", module.network.private_subnet_ids)}],securityGroups=[${module.network.tasks_security_group_id}],assignPublicIp=DISABLED}'",
  ]) : null
}
