output "listener_arn" { value = aws_lb_listener.http.arn }
output "target_group_arn" { value = aws_lb_target_group.app.arn }
output "dns_name" { value = aws_lb.main.dns_name }
output "arn" { value = aws_lb.main.arn }
