# PLM support triage: an end-to-end LangGraph agent on AWS

A support engineer pastes a question and a log:

> *NX Integration 2312 crashes after our Teamcenter upgrade. What is the fix, what else is affected, which sites run this version, and raise a ticket.*

The agent finds five intents, runs its sub-agents in parallel, answers with sources, and creates the ticket only after a support lead approves it.

All documents, error codes, sites and customers here are made up. Product names are only used as labels. This is not vendor documentation.

![Screen](docs/img/screen.png)

## Architecture

![Architecture](docs/img/architecture.png)

## Agent flow

![Agent flow](docs/img/agent-graph.png)

## Deployment

![Deployment](docs/img/deployment.png)

The diagram sources are the `.mmd` files in [docs](docs).

## Run it

You need Python 3.12+ and PostgreSQL 16 with pgvector. No cloud account or model key.

```bash
docker compose up -d db          # or your own PostgreSQL: plm / plm / plm
make setup && source .venv/bin/activate
make data                        # 100 products: bronze -> silver -> gold -> indexes
make run                         # http://localhost:8000
```

Ask as **asha**, then switch to **ravi** to approve. Open **Time travel** to replay a step or change the release.

| Command | What it shows |
|---|---|
| `make test` | All tests |
| `make eval` | DeepEval gate |
| `make canary` | A good release goes 10% → 50% → 100% |
| `make canary-bad` | A bad release is rolled back |
| `docker compose up --build` | Full local stack with an AWS emulator, OpenSearch, Gremlin and Ontop: see [local AWS](docs/local-aws.md) |

On Windows, use WSL for the `make` commands.

## Agent builder (Bedrock AgentCore)

Add an entry to [config/agents.yaml](config/agents.yaml) and you have a new agent: instructions, model, tools, which data it may see, and the questions it must answer correctly before it goes live. No code.

```yaml
docs_helper:
  instructions: You help PLM support engineers find the right documentation. ...
  tools: [search_docs, get_topic, lookup_error]
  tenant: demo
  groups: [plm-support]
  checks:
    - { ask: "How do I fix NX-301?", must_contain: [trust store] }
```

| | Runs on | Good for |
|---|---|---|
| Agents from `agents.yaml` | AgentCore **Harness**: AWS runs the agent loop | Simple question-and-answer agents |
| The LangGraph triage agent | ECS, or AgentCore **Runtime** with the same code | Fixed steps, approvals, time travel |

Built agents get read-only tools only. They can't create tickets, and shell and file access is off. Each version is checked on a `candidate` endpoint before `prod` moves to it. AgentCore moves `prod` in one step: the 10% canary exists only on ECS.

## Where things are

| Part | Code |
|---|---|
| Nodes, edges, parallel waves, retries, pauses | `src/plm/graph/build.py` |
| PostgreSQL checkpointer, replay, fork | `src/plm/runtime.py` |
| Semantic and episodic memory | `src/plm/memory.py` |
| DITA parsing and bronze/silver/gold (Delta) | `src/plm/lake/` |
| S3 → EventBridge → SQS worker, Textract for PDFs | `src/plm/ingest/` |
| CubeRAG and OpenSearch | `src/plm/stores/search.py` |
| Gremlin graph (Neptune) | `src/plm/stores/graph.py` |
| Ontop mapping and SPARQL | `ontology/`, `src/plm/stores/ontology.py` |
| Tool policy per node and role | `config/tool_policy.yaml`, `src/plm/policy.py`, `src/plm/gateway.py` |
| MCP servers | `src/plm/servers/mcp_servers.py` |
| A2A server and ticketing agent | `src/plm/servers/triage_agent.py`, `ticket_agent.py` |
| DeepEval gate | `src/plm/evals/` |
| Versioned indexes and release manifest | `src/plm/release/index_manager.py` |
| Blue/green canary | local: `src/plm/release/canary.py`; AWS: `infra/aws/services.tf`, `gate.py`, `alarms.tf` |
| AgentCore: runtime app, builder and deployment | `src/plm/agentcore/`, `src/plm/servers/builder_mcp.py`, `infra/aws/agentcore.tf` |
| Pipelines | `.github/workflows/` |

## Everything is configured in `config/`

| Change | Effect |
|---|---|
| Add a row to `products.yaml` | That product is processed; no code change |
| `cube.yaml` routing or filters | New release, no re-indexing |
| `families.yaml` chunking | A new index version for that family only, built next to the live one |
| Embedding model in `models.yaml` | New index versions for all families |
| `tool_policy.yaml`, `models.yaml` | DeepEval gate, then canary |

Each release writes a manifest with its config version and exact indexes, so going back to an old release brings back app, config and index together.

## Safety rules that are tested

- A built agent has only its own read-only tools, one tenant and fixed groups.
- A new agent version that fails its checks never gets users, and a rollback never picks it.
- A tool call needs the right node, the right role, a free call slot and, for tickets, a person's approval of that exact text.
- The MCP server checks all of this again from a signed, two-minute, single-tool token.
- Nobody approves their own request. Another agent can never approve.
- Replaying history or retrying never creates a second ticket.
- Text in logs and documents is data. It can't trigger tools or write memory.
- Customers never see each other's sites, threads or memory.

## What has been checked, and what has not

| Checked by running it | Not yet checked |
|---|---|
| Graph, checkpointer, time travel, memory on real PostgreSQL + pgvector | Any deployment to a real AWS account |
| 100-product pipeline, also with Delta tables on an emulated S3 | Bedrock models: only the request format is tested |
| S3 → EventBridge → SQS → worker → index, on AWS Emulator, Floci and LocalEmu | Textract on real PDFs: only its response format is tested |
| MCP and A2A, in-process and as separate services | Neptune itself: CI uses Gremlin Server |
| DeepEval gate, canary promotion and rollback, on two local copies | ECS traffic shifting and Cognito sign-in |
| AgentCore request format, both start commands over HTTP, and every deployment request against AWS's published API model | AgentCore itself: no agent has run there yet |
| Real OpenSearch, Gremlin Server and Ontop, and the full Docker Compose stack, in CI | Load and cost at real scale |

The `rules` model used offline matches keywords. Its perfect DeepEval score shows that the plumbing works, **not** that a language model answers well. Write your own golden questions and set `EVAL_JUDGE=bedrock` before trusting the scores.

To deploy, see [docs/deploy.md](docs/deploy.md).
