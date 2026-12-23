# Deploy to AWS

**This costs money.** NAT gateway, OpenSearch, Neptune, RDS, the load balancer and Fargate run all the time, even with no users. Check the AWS price calculator first, and run `terraform destroy` when you finish testing.

## Once

1. Create an S3 bucket for Terraform state, and an ACM certificate for your host name in the same region.
2. In Bedrock, enable the models named in `config/models.yaml`. Change the ids if your region offers others.
3. In GitHub, create the environments `dev` and `prod`. Add a required reviewer to `prod`.
4. Set these variables on each environment: `AWS_REGION`, `CERTIFICATE_ARN`, `PUBLIC_HOST`, `TF_STATE_BUCKET`, `AWS_ROLE_ARN`.
5. The GitHub sign-in role is itself created by Terraform, so create it and the image registry from your own machine first:

   ```bash
   cd infra/aws
   terraform init -backend-config=bucket=<state bucket> -backend-config=key=plm-triage/dev.tfstate -backend-config=region=<region>
   terraform apply -target=aws_iam_role_policy_attachment.github -target=aws_ecr_repository.app \
     -var image=none -var ontop_image=none -var release_id=none -var certificate_arn=<arn> -var public_host=<host>
   terraform output github_role      # this is AWS_ROLE_ARN
   ```

6. Upload your DITA to `s3://<lake bucket>/raw/<product>/`, and load your sites into `plm_site` and `plm_installation`. Point your host name at `alb_dns`.
7. Create users in Cognito. An administrator sets `custom:plm_role`, `custom:tenant` and `custom:plm_groups`.

## Each release

Run the **release** workflow. It does this:

| Step | If it fails |
|---|---|
| Build, sign and push the image | Nothing changed |
| Build the lake and new index versions, check recall | Blue keeps serving its own indexes |
| ECS starts green at 0% and the gate runs DeepEval on it | ECS stops; blue keeps serving |
| 10% of users for 15 minutes, watched by two alarms | ECS rolls back |
| 100%, then 10 more minutes before blue is removed | ECS rolls back |
| Tool servers, worker and A2A move to the new release | Run the previous release again |

To go back later, start the workflow from the older commit.

## AgentCore (optional)

It is off by default. Set the environment variable `AGENTCORE` to `true` in GitHub, and use a region that has AgentCore Runtime and Harness, with subnets in availability zones that AgentCore supports. It is billed by use, on top of the rest.

The release workflow then runs these after the ECS canary:

| Command | What it does |
|---|---|
| `python -m plm.agentcore.deploy runtime apply` | New version of the LangGraph agent, DeepEval on `candidate`, then `prod` |
| `python -m plm.agentcore.deploy agents plan` | Lists the agents in `config/agents.yaml` and which are new |
| `python -m plm.agentcore.deploy agents apply` | New version of each changed agent, its own checks on `candidate`, then `prod` |
| `python -m plm.agentcore.deploy rollback <name>` | `prod` goes back to what was live before. The LangGraph agent is called `triage` |
| `python -m plm.agentcore.deploy agents prune` | Deletes agents that are no longer in `agents.yaml` |

To run them yourself: `terraform output -json agentcore > agentcore.json`, then set `AGENTCORE_SETTINGS=agentcore.json`. `runtime apply` also needs `EVAL_TOKEN` from the app secret.

Two things check a call to the LangGraph agent: IAM decides which application may call it, and `user_token` in the request, a Cognito ID token, says which person is asking. Everyone who may invoke a **built** agent sees that agent's tenant and groups, so give `bedrock-agentcore:InvokeHarness` only to the right people.

`terraform destroy` does not remove these agents. Delete them in the AgentCore console first.

## Before production

- The GitHub role has `AdministratorAccess`. Replace it with your own limited policy.
- Give Ontop its own read-only database user. It now uses the application's user.
- Tool servers are shared by blue and green. Keep every MCP change compatible with the previous release.
- A thread paused for approval can't continue on a release whose graph has a different shape. The user is told to start again.
- A2A tasks are kept in memory. After a restart the caller has to send the question again with the same context id; the thread itself is safe in PostgreSQL. For more than one `a2a` copy, use the SDK's `DatabaseTaskStore`.
- When a canary has finished, remove old indexes with `index_manager.cleanup([...releases to keep])`.
