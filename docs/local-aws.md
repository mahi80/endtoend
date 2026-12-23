# AWS on your own machine

The code only needs `AWS_ENDPOINT_URL`, so any emulator on port 4566 works.

| | [Floci](https://github.com/floci-io/floci) | [LocalEmu](https://localemu.cloud) |
|---|---|---|
| Licence | MIT, no account | Apache 2.0, no account |
| Start | `docker run -p 4566:4566 floci/floci:latest` | `pip install localemu`, then `localemu start` |
| S3, EventBridge, SQS | Yes, tested in CI | Yes, tested by hand |
| Bedrock | Placeholder answers | Placeholder answers, or a real local model with `BEDROCK_BACKEND=ollama` |
| Neptune | Runs a real Gremlin Server; its default setup wants numeric ids, so we use our own container | Management calls only; use the Gremlin container |
| Textract | Dummy blocks | Dummy blocks |

Found while testing LocalEmu 1.4: its Bedrock supports `InvokeModel` but not `Converse`. That is why `src/plm/llm.py` uses `InvokeModel`, which also works on real AWS.

## Ingestion only

```bash
export AWS_ENDPOINT_URL=http://localhost:4566 AWS_ACCESS_KEY_ID=test AWS_SECRET_ACCESS_KEY=test
export RAW_URI=s3://plm-lake/raw LAKE_URI=s3://plm-lake/lake INGEST_QUEUE_URL=http://localhost:4566/000000000000/plm-ingest PYTHONPATH=src
python -m plm.ingest.bootstrap --upload
python -m plm.lake.pipeline && python -m plm.release.index_manager dev
python -m plm.ingest.worker          # now change a file in s3://plm-lake/raw/ and ask about it
```

## Everything

`docker compose up --build` starts the emulator, OpenSearch, Gremlin Server, Ontop, Jaeger, the MCP servers, the ticketing agent, the worker and the app. Give Docker at least 6 GB of memory. Traces are at http://localhost:16686.
