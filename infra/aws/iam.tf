locals {
  trust = { for s in ["ecs-tasks", "ecs", "lambda", "states", "scheduler"] : s => jsonencode({
    Version = "2012-10-17", Statement = [{ Effect = "Allow", Principal = { Service = "${s}.amazonaws.com" }, Action = "sts:AssumeRole" }]
  }) }
}

resource "aws_iam_role" "execution" {
  name               = "${local.id}-execution"
  assume_role_policy = local.trust["ecs-tasks"]
}

resource "aws_iam_role_policy_attachment" "execution" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "execution" {
  role = aws_iam_role.execution.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = "secretsmanager:GetSecretValue", Resource = aws_secretsmanager_secret.app.arn }
  ] })
}

resource "aws_iam_role" "task" {
  name               = "${local.id}-task"
  assume_role_policy = local.trust["ecs-tasks"]
}

resource "aws_iam_role_policy" "task" {
  role = aws_iam_role.task.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject"], Resource = "${aws_s3_bucket.lake.arn}/*" },
    { Effect = "Allow", Action = "s3:ListBucket", Resource = aws_s3_bucket.lake.arn },
    { Effect = "Allow", Action = ["sqs:ReceiveMessage", "sqs:DeleteMessage", "sqs:GetQueueAttributes"], Resource = aws_sqs_queue.ingest.arn },
    { Effect = "Allow", Action = "bedrock:InvokeModel", Resource = local.bedrock_models },
    { Effect = "Allow", Action = ["textract:StartDocumentAnalysis", "textract:GetDocumentAnalysis"], Resource = "*" },
    { Effect = "Allow", Action = "es:ESHttp*", Resource = "arn:aws:es:${var.region}:${local.acct}:domain/${substr(local.id, 0, 28)}/*" },
    { Effect = "Allow", Action = ["neptune-db:connect", "neptune-db:ReadDataViaQuery", "neptune-db:WriteDataViaQuery", "neptune-db:DeleteDataViaQuery"],
    Resource = "arn:aws:neptune-db:${var.region}:${local.acct}:${aws_neptune_cluster.main.cluster_resource_id}/*" },
    { Effect = "Allow", Action = ["xray:PutTraceSegments", "xray:PutTelemetryRecords", "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams", "logs:DescribeLogGroups"], Resource = "*" }
  ] })
}

resource "aws_iam_role" "ecs_lb" {
  name               = "${local.id}-ecs-lb"
  assume_role_policy = local.trust["ecs"]
}

resource "aws_iam_role_policy" "ecs_lb" { # lets ECS move traffic between blue and green
  role = aws_iam_role.ecs_lb.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["elasticloadbalancing:DescribeListeners", "elasticloadbalancing:DescribeRules", "elasticloadbalancing:DescribeTargetGroups", "elasticloadbalancing:DescribeTargetHealth"], Resource = "*" },
    { Effect = "Allow", Action = ["elasticloadbalancing:ModifyListener", "elasticloadbalancing:ModifyRule"], Resource = [aws_lb_listener.prod.arn, aws_lb_listener.test.arn, aws_lb_listener_rule.prod.arn, aws_lb_listener_rule.test.arn] },
    { Effect = "Allow", Action = ["elasticloadbalancing:RegisterTargets", "elasticloadbalancing:DeregisterTargets"], Resource = [for t in aws_lb_target_group.app : t.arn] }
  ] })
}

resource "aws_iam_role" "ecs_hook" {
  name               = "${local.id}-ecs-hook"
  assume_role_policy = local.trust["ecs"]
}

resource "aws_iam_role_policy" "ecs_hook" {
  role   = aws_iam_role.ecs_hook.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Action = "lambda:InvokeFunction", Resource = aws_lambda_function.gate.arn }] })
}

locals {
  run_job = [
    { Effect = "Allow", Action = "ecs:RunTask", Resource = "${aws_ecs_task_definition.job.arn_without_revision}:*" },
    { Effect = "Allow", Action = ["ecs:DescribeTasks", "ecs:StopTask"], Resource = "arn:aws:ecs:${var.region}:${local.acct}:task/${aws_ecs_cluster.main.name}/*" },
    { Effect = "Allow", Action = "iam:PassRole", Resource = [aws_iam_role.execution.arn, aws_iam_role.task.arn], Condition = { StringEquals = { "iam:PassedToService" = "ecs-tasks.amazonaws.com" } } }
  ]
}

resource "aws_iam_role" "gate" {
  name               = "${local.id}-gate"
  assume_role_policy = local.trust["lambda"]
}

resource "aws_iam_role_policy" "gate" {
  role = aws_iam_role.gate.id
  policy = jsonencode({ Version = "2012-10-17", Statement = concat(local.run_job, [
    { Effect = "Allow", Action = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"], Resource = "*" }
  ]) })
}

resource "aws_iam_role" "sfn" {
  name               = "${local.id}-sfn"
  assume_role_policy = local.trust["states"]
}

resource "aws_iam_role_policy" "sfn" {
  role = aws_iam_role.sfn.id
  policy = jsonencode({ Version = "2012-10-17", Statement = concat(local.run_job, [
    { Effect = "Allow", Action = "sns:Publish", Resource = aws_sns_topic.alerts.arn },
    { Effect = "Allow", Action = ["events:PutTargets", "events:PutRule", "events:DescribeRule"], Resource = "arn:aws:events:${var.region}:${local.acct}:rule/StepFunctionsGetEventsForECSTaskRule" }
  ]) })
}

resource "aws_iam_role" "scheduler" {
  name               = "${local.id}-scheduler"
  assume_role_policy = local.trust["scheduler"]
}

resource "aws_iam_role_policy" "scheduler" {
  role   = aws_iam_role.scheduler.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [{ Effect = "Allow", Action = "states:StartExecution", Resource = aws_sfn_state_machine.nightly.arn }] })
}

# ---- GitHub Actions signs in with OIDC: no stored AWS keys ----
resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://token.actions.githubusercontent.com"
  client_id_list = ["sts.amazonaws.com"]
}

resource "aws_iam_role" "github" {
  name = "${local.id}-github"
  assume_role_policy = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Action = "sts:AssumeRoleWithWebIdentity", Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
    Condition = { StringEquals = {
      "token.actions.githubusercontent.com:aud" = "sts.amazonaws.com"
      "token.actions.githubusercontent.com:sub" = "repo:${var.github_repo}:environment:${var.env}" # only runs that passed the environment's approval
    } }
  }] })
}

resource "aws_iam_role_policy_attachment" "github" { # narrow this to your own rules before production
  role       = aws_iam_role.github.name
  policy_arn = "arn:aws:iam::aws:policy/AdministratorAccess"
}
