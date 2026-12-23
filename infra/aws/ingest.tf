# ---- a file lands in S3 -> EventBridge -> SQS -> worker ----
resource "aws_sqs_queue" "dlq" {
  name                      = "${local.id}-ingest-dlq"
  message_retention_seconds = 1209600
}

resource "aws_sqs_queue" "ingest" {
  name                       = "${local.id}-ingest"
  visibility_timeout_seconds = 900
  redrive_policy             = jsonencode({ deadLetterTargetArn = aws_sqs_queue.dlq.arn, maxReceiveCount = 3 })
}

resource "aws_cloudwatch_event_rule" "raw" {
  name = "${local.id}-raw-file"
  event_pattern = jsonencode({
    source        = ["aws.s3"]
    "detail-type" = ["Object Created"]
    detail        = { bucket = { name = [aws_s3_bucket.lake.id] }, object = { key = [{ prefix = "raw/" }] } }
  })
}

resource "aws_cloudwatch_event_target" "raw" {
  rule = aws_cloudwatch_event_rule.raw.name
  arn  = aws_sqs_queue.ingest.arn
}

resource "aws_sqs_queue_policy" "ingest" {
  queue_url = aws_sqs_queue.ingest.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { Service = "events.amazonaws.com" }, Action = "sqs:SendMessage", Resource = aws_sqs_queue.ingest.arn,
    Condition = { ArnEquals = { "aws:SourceArn" = aws_cloudwatch_event_rule.raw.arn } } }]
  })
}

# ---- nightly full run: Step Functions ----
resource "aws_sfn_state_machine" "nightly" {
  name     = "${local.id}-nightly"
  role_arn = aws_iam_role.sfn.arn
  definition = templatefile("${path.module}/nightly.asl.json", {
    cluster = aws_ecs_cluster.main.arn
    task    = aws_ecs_task_definition.job.arn_without_revision
    subnets = jsonencode(aws_subnet.private[*].id)
    sg      = aws_security_group.app.id
    release = var.release_id
    topic   = aws_sns_topic.alerts.arn
  })
  depends_on = [aws_ecs_service.app] # nightly runs switch to a new release only after its canary succeeded
}

resource "aws_scheduler_schedule" "nightly" {
  name                         = "${local.id}-nightly"
  schedule_expression          = "cron(0 1 * * ? *)"
  schedule_expression_timezone = "Asia/Kolkata"
  flexible_time_window { mode = "OFF" }
  target {
    arn      = aws_sfn_state_machine.nightly.arn
    role_arn = aws_iam_role.scheduler.arn
  }
}
