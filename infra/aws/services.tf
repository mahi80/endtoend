resource "aws_ecr_repository" "app" {
  name                 = var.name
  image_tag_mutability = "IMMUTABLE"
  image_scanning_configuration { scan_on_push = true }
}

resource "aws_ecs_cluster" "main" {
  name = local.id
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_cloudwatch_log_group" "app" {
  name              = "/ecs/${local.id}"
  retention_in_days = 30
}

resource "aws_service_discovery_private_dns_namespace" "main" {
  name = "${local.id}.internal"
  vpc  = aws_vpc.main.id
}

locals {
  internal = "${local.id}.internal"
  env = {
    PLM_MODE         = "cloud"
    AWS_REGION       = var.region
    RELEASE_ID       = var.release_id
    LAKE_URI         = "s3://${aws_s3_bucket.lake.id}/lake"
    RAW_URI          = "s3://${aws_s3_bucket.lake.id}/raw"
    MANIFEST_BUCKET  = aws_s3_bucket.lake.id
    PLM_MANIFESTS    = "/tmp/releases"
    OPENSEARCH_URL   = "https://${aws_opensearch_domain.main.endpoint}"
    GREMLIN_URL      = "wss://${aws_neptune_cluster.main.endpoint}:8182/gremlin"
    ONTOP_URL        = "http://ontop.${local.internal}:8080/sparql"
    MCP_URL          = "http://mcp.${local.internal}:8000"
    TICKET_AGENT_URL = "http://ticket.${local.internal}:9000"
    INGEST_QUEUE_URL = aws_sqs_queue.ingest.id
    PUBLIC_URL       = "https://${var.public_host}"
    ALB_ARN          = aws_lb.main.arn
  }
  secrets = [for k in ["DATABASE_URL", "TOOL_TOKEN_KEY", "EVAL_TOKEN", "A2A_CLIENTS"] : { name = k, valueFrom = "${aws_secretsmanager_secret.app.arn}:${k}::" }]
  logs = { for n in ["app", "mcp", "ticket", "worker", "a2a", "ontop", "job", "otel"] : n => {
    logDriver = "awslogs", options = { "awslogs-group" = aws_cloudwatch_log_group.app.name, "awslogs-region" = var.region, "awslogs-stream-prefix" = n }
  } }
  # internal services: same image, different command
  internal_services = {
    mcp    = { cmd = ["uvicorn", "--factory", "plm.servers.mcp_servers:app", "--host", "0.0.0.0", "--port", "8000"], port = 8000, count = 2 }
    ticket = { cmd = ["uvicorn", "--factory", "plm.servers.ticket_agent:app", "--host", "0.0.0.0", "--port", "9000"], port = 9000, count = 2 }
    worker = { cmd = ["python", "-m", "plm.ingest.worker"], port = 0, count = 1 }
    # other agents sign in with a token, not with the login page, so A2A has its own copy of the app behind its own rule
    a2a = { cmd = ["uvicorn", "plm.api:app", "--host", "0.0.0.0", "--port", "8000"], port = 8000, count = 1 }
  }
}

# ---- the agent: blue/green with canary ----
resource "aws_ecs_task_definition" "app" {
  family                   = "${local.id}-app"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 1024
  memory                   = 2048
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  container_definitions = jsonencode([
    {
      name         = "app"
      image        = var.image
      essential    = true
      command      = ["uvicorn", "plm.api:app", "--host", "0.0.0.0", "--port", "8000"]
      portMappings = [{ containerPort = 8000 }]
      environment  = [for k, v in merge(local.env, { OTEL_EXPORTER_OTLP_ENDPOINT = "http://localhost:4318" }) : { name = k, value = v }]
      secrets      = local.secrets
      healthCheck  = { command = ["CMD", "python", "-c", "import urllib.request as u;u.urlopen('http://localhost:8000/healthz')"], startPeriod = 40 }
      logConfiguration = local.logs["app"]
    },
    {
      name             = "otel"
      image            = "public.ecr.aws/aws-observability/aws-otel-collector:latest"
      essential        = false
      environment      = [{ name = "AOT_CONFIG_CONTENT", value = file("${path.module}/otel.yaml") }]
      logConfiguration = local.logs["otel"]
    }
  ])
}

resource "aws_ecs_service" "app" {
  name                              = "app"
  cluster                           = aws_ecs_cluster.main.id
  task_definition                   = aws_ecs_task_definition.app.arn
  desired_count                     = 2
  launch_type                       = "FARGATE"
  health_check_grace_period_seconds = 60
  wait_for_steady_state             = true # so the pipeline fails when ECS rolls back
  sigint_rollback                   = true
  timeouts {
    create = "60m"
    update = "60m" # DeepEval + 15 min canary + 10 min bake
  }

  network_configuration {
    subnets         = aws_subnet.private[*].id
    security_groups = [aws_security_group.app.id]
  }

  load_balancer {
    target_group_arn = aws_lb_target_group.app["blue"].arn
    container_name   = "app"
    container_port   = 8000
    advanced_configuration {
      alternate_target_group_arn = aws_lb_target_group.app["green"].arn
      production_listener_rule   = aws_lb_listener_rule.prod.arn
      test_listener_rule         = aws_lb_listener_rule.test.arn
      role_arn                   = aws_iam_role.ecs_lb.arn
    }
  }

  deployment_configuration {
    strategy             = "CANARY"
    bake_time_in_minutes = 10
    canary_configuration {
      canary_percent              = 10
      canary_bake_time_in_minutes = 15
    }
    lifecycle_hook { # DeepEval on green while it has no user traffic
      hook_target_arn  = aws_lambda_function.gate.arn
      role_arn         = aws_iam_role.ecs_hook.arn
      lifecycle_stages = ["POST_TEST_TRAFFIC_SHIFT"]
    }
  }

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  alarms {
    enable      = true
    rollback    = true
    alarm_names = [aws_cloudwatch_metric_alarm.errors.alarm_name, aws_cloudwatch_metric_alarm.latency.alarm_name]
  }

  depends_on = [aws_iam_role_policy.ecs_lb]
}

# ---- internal services ----
resource "aws_service_discovery_service" "internal" {
  for_each = toset(["mcp", "ticket", "a2a", "ontop"])
  name     = each.key
  dns_config {
    namespace_id = aws_service_discovery_private_dns_namespace.main.id
    dns_records {
      type = "A"
      ttl  = 10
    }
  }
}

resource "aws_ecs_task_definition" "internal" {
  for_each                 = local.internal_services
  family                   = "${local.id}-${each.key}"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  container_definitions = jsonencode([{
    name             = each.key
    image            = var.image
    essential        = true
    command          = each.value.cmd
    portMappings     = each.value.port > 0 ? [{ containerPort = each.value.port }] : []
    environment      = [for k, v in merge(local.env, { TICKET_AGENT_PUBLIC_URL = "http://ticket.${local.internal}:9000/" }) : { name = k, value = v }]
    secrets          = local.secrets
    logConfiguration = local.logs[each.key]
  }])
}

resource "aws_ecs_service" "internal" {
  for_each        = local.internal_services
  name            = each.key
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.internal[each.key].arn
  desired_count   = each.value.count
  launch_type     = "FARGATE"
  network_configuration {
    subnets         = aws_subnet.private[*].id
    security_groups = [aws_security_group.app.id]
  }
  dynamic "service_registries" {
    for_each = each.value.port > 0 ? [1] : []
    content { registry_arn = aws_service_discovery_service.internal[each.key].arn }
  }
  dynamic "load_balancer" {
    for_each = each.key == "a2a" ? [1] : []
    content {
      target_group_arn = aws_lb_target_group.a2a.arn
      container_name   = "a2a"
      container_port   = 8000
    }
  }
  # Updated only after the canary of the main app has succeeded. Until then green talks to the old tool servers,
  # so a tool change must stay compatible with the previous release.
  depends_on = [aws_ecs_service.app, aws_lb_listener_rule.a2a]
  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }
}

resource "aws_ecs_task_definition" "ontop" {
  family                   = "${local.id}-ontop"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 2048
  execution_role_arn       = aws_iam_role.execution.arn
  volume { name = "cfg" }
  container_definitions = jsonencode([
    { # copies the mapping files out of our image, so app and mapping always have the same version
      name = "files", image = var.image, essential = false, user = "0"
      command          = ["sh", "-c", "cp /app/ontology/plm.* /cfg/ && chmod -R a+r /cfg"]
      mountPoints      = [{ sourceVolume = "cfg", containerPath = "/cfg" }]
      logConfiguration = local.logs["ontop"]
    },
    {
      name         = "ontop", image = var.ontop_image, essential = true
      dependsOn    = [{ containerName = "files", condition = "SUCCESS" }]
      portMappings = [{ containerPort = 8080 }]
      environment = [
        { name = "ONTOP_ONTOLOGY_FILE", value = "/cfg/plm.ttl" }, { name = "ONTOP_MAPPING_FILE", value = "/cfg/plm.obda" },
        { name = "ONTOP_DB_URL", value = "jdbc:postgresql://${aws_db_instance.main.address}:5432/plm?sslmode=require" },
        { name = "ONTOP_DB_DRIVER", value = "org.postgresql.Driver" }, { name = "ONTOP_DB_USER", value = "plm" }
      ]
      secrets          = [{ name = "ONTOP_DB_PASSWORD", valueFrom = "${aws_secretsmanager_secret.app.arn}:DB_PASSWORD::" }]
      mountPoints      = [{ sourceVolume = "cfg", containerPath = "/cfg", readOnly = true }]
      logConfiguration = local.logs["ontop"]
    }
  ])
}

resource "aws_ecs_service" "ontop" {
  name            = "ontop"
  cluster         = aws_ecs_cluster.main.id
  task_definition = aws_ecs_task_definition.ontop.arn
  desired_count   = 1
  launch_type     = "FARGATE"
  network_configuration {
    subnets         = aws_subnet.private[*].id
    security_groups = [aws_security_group.app.id]
  }
  service_registries { registry_arn = aws_service_discovery_service.internal["ontop"].arn }
}

# ---- one-off jobs: lake, index build, DeepEval ----
resource "aws_ecs_task_definition" "job" {
  family                   = "${local.id}-job"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 2048
  memory                   = 4096
  execution_role_arn       = aws_iam_role.execution.arn
  task_role_arn            = aws_iam_role.task.arn
  container_definitions = jsonencode([{
    name             = "job"
    image            = var.image
    essential        = true
    command          = ["python", "-m", "plm.config"]
    environment      = [for k, v in local.env : { name = k, value = v }]
    secrets          = local.secrets
    logConfiguration = local.logs["job"]
  }])
}

# ---- load balancer with sign-in ----
resource "aws_lb" "main" {
  name                       = local.id
  subnets                    = aws_subnet.public[*].id
  security_groups            = [aws_security_group.alb.id]
  drop_invalid_header_fields = true
}

resource "aws_lb_target_group" "app" {
  for_each             = toset(["blue", "green"])
  name                 = "${local.id}-${each.key}"
  port                 = 8000
  protocol             = "HTTP"
  target_type          = "ip"
  vpc_id               = aws_vpc.main.id
  deregistration_delay = 60
  health_check {
    path    = "/readyz"
    matcher = "200"
  }
}

resource "aws_lb_target_group" "a2a" {
  name                 = "${local.id}-a2a"
  port                 = 8000
  protocol             = "HTTP"
  target_type          = "ip"
  vpc_id               = aws_vpc.main.id
  deregistration_delay = 60
  health_check {
    path    = "/readyz"
    matcher = "200"
  }
}

resource "aws_lb_listener_rule" "a2a" {
  listener_arn = aws_lb_listener.prod.arn
  priority     = 10
  action {
    type             = "forward"
    target_group_arn = aws_lb_target_group.a2a.arn
  }
  condition {
    path_pattern { values = ["/a2a", "/.well-known/agent-card.json"] }
  }
}

resource "aws_lb_listener" "prod" {
  load_balancer_arn = aws_lb.main.arn
  port              = 443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.certificate_arn
  default_action {
    type = "fixed-response"
    fixed_response {
      content_type = "text/plain"
      status_code  = "404"
    }
  }
}

resource "aws_lb_listener" "test" {
  load_balancer_arn = aws_lb.main.arn
  port              = 8443
  protocol          = "HTTPS"
  ssl_policy        = "ELBSecurityPolicy-TLS13-1-2-2021-06"
  certificate_arn   = var.certificate_arn
  default_action {
    type = "fixed-response"
    fixed_response {
      content_type = "text/plain"
      status_code  = "404"
    }
  }
}

resource "aws_lb_listener_rule" "hide_metrics" {
  listener_arn = aws_lb_listener.prod.arn
  priority     = 5
  action {
    type = "fixed-response"
    fixed_response {
      content_type = "text/plain"
      status_code  = "404"
    }
  }
  condition {
    path_pattern { values = ["/metrics"] }
  }
}

resource "aws_lb_listener_rule" "prod" {
  listener_arn = aws_lb_listener.prod.arn
  priority     = 100
  action {
    type  = "authenticate-cognito"
    order = 1
    authenticate_cognito {
      user_pool_arn       = aws_cognito_user_pool.main.arn
      user_pool_client_id = aws_cognito_user_pool_client.main.id
      user_pool_domain    = aws_cognito_user_pool_domain.main.domain
    }
  }
  action {
    type  = "forward"
    order = 2
    forward {
      target_group {
        arn    = aws_lb_target_group.app["blue"].arn
        weight = 100
      }
      target_group {
        arn    = aws_lb_target_group.app["green"].arn
        weight = 0
      }
    }
  }
  condition {
    path_pattern { values = ["/*"] }
  }
  lifecycle { ignore_changes = [action] } # ECS changes the weights during a deployment
}

resource "aws_lb_listener_rule" "test" {
  listener_arn = aws_lb_listener.test.arn
  priority     = 100
  action {
    type = "forward"
    forward {
      target_group {
        arn    = aws_lb_target_group.app["blue"].arn
        weight = 100
      }
      target_group {
        arn    = aws_lb_target_group.app["green"].arn
        weight = 0
      }
    }
  }
  condition {
    path_pattern { values = ["/*"] }
  }
  lifecycle { ignore_changes = [action] }
}

resource "aws_cognito_user_pool" "main" {
  name = local.id
  admin_create_user_config { allow_admin_create_user_only = true }
  dynamic "schema" { # set by an administrator only; the app client below has no write access to them
    for_each = ["plm_role", "tenant", "plm_groups"]
    content {
      name                = schema.value
      attribute_data_type = "String"
      mutable             = true
      string_attribute_constraints {
        min_length = 0
        max_length = 256
      }
    }
  }
}

resource "aws_cognito_user_pool_client" "main" {
  name                                 = "alb"
  user_pool_id                         = aws_cognito_user_pool.main.id
  generate_secret                      = true
  allowed_oauth_flows_user_pool_client = true
  allowed_oauth_flows                  = ["code"]
  allowed_oauth_scopes                 = ["openid", "email", "profile"]
  callback_urls                        = ["https://${var.public_host}/oauth2/idpresponse"]
  supported_identity_providers         = ["COGNITO"]
  read_attributes                      = ["email", "custom:plm_role", "custom:tenant", "custom:plm_groups"]
  write_attributes                     = ["email"]
}

resource "aws_cognito_user_pool_domain" "main" {
  domain       = "${local.id}-${local.acct}"
  user_pool_id = aws_cognito_user_pool.main.id
}

# ---- deployment gate ----
data "archive_file" "gate" {
  type        = "zip"
  source_file = "${path.module}/gate.py"
  output_path = "${path.module}/.build/gate.zip"
}

resource "aws_lambda_function" "gate" {
  function_name    = "${local.id}-gate"
  role             = aws_iam_role.gate.arn
  runtime          = "python3.13"
  handler          = "gate.handler"
  filename         = data.archive_file.gate.output_path
  source_code_hash = data.archive_file.gate.output_base64sha256
  timeout          = 30
  environment {
    variables = {
      CLUSTER  = aws_ecs_cluster.main.arn
      TASK     = aws_ecs_task_definition.job.arn
      SUBNETS  = join(",", aws_subnet.private[*].id)
      SG       = aws_security_group.app.id
      TEST_URL = "https://${var.public_host}:8443"
    }
  }
}

output "url" { value = "https://${var.public_host}" }
output "alb_dns" { value = aws_lb.main.dns_name }
output "ecr" { value = aws_ecr_repository.app.repository_url }
output "cluster" { value = aws_ecs_cluster.main.name }
output "job_task" { value = aws_ecs_task_definition.job.family }
output "lake_bucket" { value = aws_s3_bucket.lake.id }
output "job_network" {
  value = jsonencode({ awsvpcConfiguration = { subnets = aws_subnet.private[*].id, securityGroups = [aws_security_group.app.id], assignPublicIp = "DISABLED" } })
}
output "github_role" { value = aws_iam_role.github.arn }
