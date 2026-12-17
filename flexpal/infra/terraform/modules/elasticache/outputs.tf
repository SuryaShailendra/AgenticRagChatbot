output "endpoint" {
  description = "Host only, for REDIS_HOST."
  value       = aws_elasticache_cluster.main.cache_nodes[0].address
}

output "port" { value = aws_elasticache_cluster.main.port }
output "security_group_id" { value = aws_security_group.cache.id }
output "cluster_id" { value = aws_elasticache_cluster.main.cluster_id }
