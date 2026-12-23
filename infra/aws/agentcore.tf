# Bedrock AgentCore: IAM and settings only. The agents and their versions are made by `python -m plm.agentcore.deploy`,
# because Terraform can't run checks between "make a new version" and "send users to it".
variable "agentcore_image" {
  description = "ARM64 image, target agentcore. Empty: AgentCore is not used."
  default     = ""
}

locals {
  builder_agents = yamldecode(file("${path.module}/../../config/agents.yaml"))
  agentcore_trust = jsonencode({ Version = "2012-10-17", Statement = [{
    Effect = "Allow", Principal = { Service = "bedrock-agentcore.amazonaws.com" }, Action = "sts:AssumeRole"
    Condition = {
      StringEquals = { "aws:SourceAccount" = local.acct }
      ArnLike      = { "aws:SourceArn" = "arn:aws:bedrock-agentcore:${var.region}:${local.acct}:*" }
    }
  }] })
}

resource "aws_iam_role" "agentcore" { # the LangGraph agent and the tool servers
  name               = "${local.id}-agentcore"
  assume_role_policy = local.agentcore_trust
}

resource "aws_iam_role_policy" "agentcore" {
  role = aws_iam_role.agentcore.id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["ecr:BatchGetImage", "ecr:GetDownloadUrlForLayer"], Resource = aws_ecr_repository.app.arn },
    { Effect = "Allow", Action = "ecr:GetAuthorizationToken", Resource = "*" },
    { Effect = "Allow", Action = "secretsmanager:GetSecretValue", Resource = aws_secretsmanager_secret.app.arn },
    { Effect = "Allow", Action = "s3:GetObject", Resource = "${aws_s3_bucket.lake.arn}/releases/*" },
    { Effect = "Allow", Action = "bedrock:InvokeModel", Resource = local.bedrock_models },
    { Effect = "Allow", Action = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams", "logs:DescribeLogGroups"], Resource = "arn:aws:logs:${var.region}:${local.acct}:log-group:/aws/bedrock-agentcore/*" },
    { Effect = "Allow", Action = ["xray:PutTraceSegments", "xray:PutTelemetryRecords"], Resource = "*" }
  ] })
}

resource "aws_iam_role" "builder" { # one per agent in config/agents.yaml: its own tools and nothing else
  for_each           = local.builder_agents
  name               = "${local.id}-agent-${each.key}"
  assume_role_policy = local.agentcore_trust
}

resource "aws_iam_role_policy" "builder" {
  for_each = local.builder_agents
  role     = aws_iam_role.builder[each.key].id
  policy = jsonencode({ Version = "2012-10-17", Statement = [
    { Effect = "Allow", Action = ["bedrock:InvokeModel", "bedrock:InvokeModelWithResponseStream"], Resource = local.bedrock_models },
    { Effect = "Allow", Action = "bedrock-agentcore:InvokeAgentRuntime", Resource = "arn:aws:bedrock-agentcore:${var.region}:${local.acct}:runtime/plm_tools_${var.env}_${each.key}-*" },
    { Effect = "Allow", Action = ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents", "logs:DescribeLogStreams", "logs:DescribeLogGroups"], Resource = "arn:aws:logs:${var.region}:${local.acct}:log-group:/aws/bedrock-agentcore/*" }
  ] })
}

output "agentcore" {
  value = {
    env_name        = var.env
    region          = var.region
    image           = var.agentcore_image
    subnets         = aws_subnet.private[*].id
    security_groups = [aws_security_group.app.id]
    runtime_role    = aws_iam_role.agentcore.arn
    harness_roles   = { for n, r in aws_iam_role.builder : n => r.arn }
    env = merge(local.env, {
      APP_SECRET_ARN    = aws_secretsmanager_secret.app.arn # the name of the secret, not its value
      COGNITO_ISSUER    = "https://cognito-idp.${var.region}.amazonaws.com/${aws_cognito_user_pool.main.id}"
      COGNITO_CLIENT_ID = aws_cognito_user_pool_client.main.id
    })
  }
}
