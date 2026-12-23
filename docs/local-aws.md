# AWS on your own machine

The code only needs `AWS_ENDPOINT_URL`, so any of these emulators works.

| | [AWS Emulator](https://github.com/aws/aws-emulator) (by AWS) | [Floci](https://github.com/floci-io/floci) | [LocalEmu](https://localemu.cloud) |
|---|---|---|---|
| Best for | Checking that AWS would accept our calls | The full local stack | A quick start without Docker |
| S3, EventBridge, SQS flow | Tested in CI | Tested in CI | Tested by hand |
| Bedrock | Fixed answers, `InvokeModel` and `Converse` | Fixed answers | Fixed answers, or a local model with `BEDROCK_BACKEND=ollama`; no `Converse` |
| Data after a restart | Gone | See its docs | See its docs |
| Port | 9297, HTTPS with its own certificate | 4566 | 4566 |

`python infra/probe_emulator.py` lists which of the AWS calls we use an emulator answers. It checks that a call is accepted, not that a database or search engine really runs behind it.

## AWS Emulator

```bash
docker build -t aws-emulator -f docker/aws-emulator.Dockerfile docker
mkdir -p ~/.aws/emulator
docker run -d --name emu --memory=2g --user "$(id -u):$(id -g)" -e HOME="$HOME" -v "$HOME/.aws/emulator:$HOME/.aws/emulator" -p 127.0.0.1:9297:9297 aws-emulator
D=~/.aws/emulator/9297
export AWS_ENDPOINT_URL=https://127.0.0.1:9297 AWS_SHARED_CREDENTIALS_FILE=$D/emulator_credentials AWS_CONFIG_FILE=$D/config AWS_CA_BUNDLE=$D/ca.pem
export AWS_REGION=us-east-1 AWS_DEFAULT_REGION=us-east-1 AWS_EC2_METADATA_DISABLED=true AWS_DISABLE_HOST_PREFIX_INJECTION=true
python infra/probe_emulator.py
```

It found a mistake the other two let through: the local setup did not allow EventBridge to write to the queue, so events were dropped, as on real AWS.

## Note on Bedrock

Found while testing LocalEmu 1.4: its Bedrock supports `InvokeModel` but not `Converse`. That is why `src/plm/llm.py` uses `InvokeModel`, which also works on real AWS.

## Ingestion only (Floci or LocalEmu)

```bash
export AWS_ENDPOINT_URL=http://localhost:4566 AWS_ACCESS_KEY_ID=test AWS_SECRET_ACCESS_KEY=test
export RAW_URI=s3://plm-lake/raw LAKE_URI=s3://plm-lake/lake INGEST_QUEUE_URL=http://localhost:4566/000000000000/plm-ingest PYTHONPATH=src
python -m plm.ingest.bootstrap --upload
python -m plm.lake.pipeline && python -m plm.release.index_manager dev
python -m plm.ingest.worker          # now change a file in s3://plm-lake/raw/ and ask about it
```

## Everything

`docker compose up --build` starts the emulator, OpenSearch, Gremlin Server, Ontop, Jaeger, the MCP servers, the ticketing agent, the worker and the app. Give Docker at least 6 GB of memory. Traces are at http://localhost:16686.
