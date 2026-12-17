output "schedule_name" { value = aws_scheduler_schedule.sync.name }
output "dlq_url" { value = aws_sqs_queue.dlq.url }
output "alarm_name" { value = aws_cloudwatch_metric_alarm.dlq.alarm_name }
