# ---- lake: raw files, Delta tables, release manifests ----
resource "aws_s3_bucket" "lake" { bucket = "${local.id}-lake-${local.acct}" }

resource "aws_s3_bucket_versioning" "lake" {
  bucket = aws_s3_bucket.lake.id
  versioning_configuration { status = "Enabled" }
}

resource "aws_s3_bucket_public_access_block" "lake" {
  bucket                  = aws_s3_bucket.lake.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_notification" "lake" {
  bucket      = aws_s3_bucket.lake.id
  eventbridge = true
}

# ---- PostgreSQL: checkpoints, memory, tickets, relational data ----
resource "random_password" "db" {
  length  = 32
  special = false
}

resource "random_password" "tool_key" {
  length  = 48
  special = false
}

resource "random_password" "eval" {
  length  = 40
  special = false
}

resource "random_password" "a2a" {
  length  = 40
  special = false
}

resource "aws_db_subnet_group" "main" {
  name       = local.id
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_db_instance" "main" {
  identifier                   = local.id
  engine                       = "postgres"
  engine_version               = "16"
  instance_class               = "db.t4g.medium"
  allocated_storage            = 30
  max_allocated_storage        = 200
  db_name                      = "plm"
  username                     = "plm"
  password                     = random_password.db.result
  db_subnet_group_name         = aws_db_subnet_group.main.name
  vpc_security_group_ids       = [aws_security_group.data.id]
  storage_encrypted            = true
  multi_az                     = var.env == "prod"
  backup_retention_period      = 7
  deletion_protection          = var.env == "prod"
  skip_final_snapshot          = var.env != "prod"
  final_snapshot_identifier    = "${local.id}-final"
  performance_insights_enabled = true
}

resource "aws_secretsmanager_secret" "app" { name = "${local.id}/app" }

resource "aws_secretsmanager_secret_version" "app" {
  secret_id = aws_secretsmanager_secret.app.id
  secret_string = jsonencode({
    DATABASE_URL   = "postgresql://plm:${random_password.db.result}@${aws_db_instance.main.address}:5432/plm?sslmode=require"
    TOOL_TOKEN_KEY = random_password.tool_key.result
    EVAL_TOKEN     = random_password.eval.result
    DB_PASSWORD    = random_password.db.result
    A2A_CLIENTS    = jsonencode({ (random_password.a2a.result) = { id = "agent:partner", tenant = "demo", role = "support_engineer", groups = ["plm-support"] } })
  })
}

# ---- OpenSearch: one index per product family ----
resource "aws_opensearch_domain" "main" {
  domain_name    = substr(local.id, 0, 28)
  engine_version = "OpenSearch_2.19"
  cluster_config {
    instance_type          = "t3.small.search"
    instance_count         = 2
    zone_awareness_enabled = true
    zone_awareness_config { availability_zone_count = 2 }
  }
  ebs_options {
    ebs_enabled = true
    volume_size = 20
    volume_type = "gp3"
  }
  vpc_options {
    subnet_ids         = aws_subnet.private[*].id
    security_group_ids = [aws_security_group.data.id]
  }
  encrypt_at_rest { enabled = true }
  node_to_node_encryption { enabled = true }
  domain_endpoint_options {
    enforce_https       = true
    tls_security_policy = "Policy-Min-TLS-1-2-2019-07"
  }
  access_policies = jsonencode({
    Version = "2012-10-17"
    Statement = [{ Effect = "Allow", Principal = { AWS = aws_iam_role.task.arn }, Action = "es:ESHttp*",
    Resource = "arn:aws:es:${var.region}:${local.acct}:domain/${substr(local.id, 0, 28)}/*" }]
  })
}

# ---- Neptune: dependency graph (Gremlin) ----
resource "aws_neptune_subnet_group" "main" {
  name       = local.id
  subnet_ids = aws_subnet.private[*].id
}

resource "aws_neptune_cluster" "main" {
  cluster_identifier                  = local.id
  engine                              = "neptune"
  neptune_subnet_group_name           = aws_neptune_subnet_group.main.name
  vpc_security_group_ids              = [aws_security_group.data.id]
  iam_database_authentication_enabled = true
  storage_encrypted                   = true
  skip_final_snapshot                 = var.env != "prod"
  final_snapshot_identifier           = "${local.id}-final"
  serverless_v2_scaling_configuration {
    min_capacity = 1
    max_capacity = 4
  }
}

resource "aws_neptune_cluster_instance" "main" {
  cluster_identifier = aws_neptune_cluster.main.id
  instance_class     = "db.serverless"
  engine             = "neptune"
}
