# aws-mcp

aws-mcp lets an LLM agent in another container call AWS in several accounts with the normal `aws` CLI or boto3. The agent never holds real credentials. Personal data in S3 object bodies, CloudWatch Logs events and Athena query results is masked with [nonnymizer](https://github.com/krezreb/nonnymizer).

- Port 8080: SigV4 re-signing proxy. The agent points `endpoint_url` here.
- Port 8000: MCP server at `/mcp`, with one tool, `list_accounts`.

See [SPEC.md](SPEC.md) for the design, masking rules and known limits.

## Run

```bash
git submodule update --init
make up                          # docker compose up -d --build
make up NETWORK=agent_net,other  # also join existing Docker networks (comma separated)
make down
make logs                        # follow logs
make up NER_MODEL=en_core_web_trf NER_CASE=title NER_TORCH=cpu  # more accurate names, slower, bigger image
make up NER_MODEL=                                              # no NER
make up MASK_MODE=synthetic                                     # realistic fake values (user1@example.com) instead of __EMAIL_ADDRESS_1__
make up MASK_MODE=placeholder                                   # __EMAIL_ADDRESS__ for every email, no numbers
```

`NER_MODEL`, `NER_MODEL_VERSION` and `NER_TORCH` are build arguments. `make up` rebuilds the image, so changing them takes effect. `NER_CASE` is read at runtime.

Accounts come from two read-only mounts. Use either one, or both:

- `${AWSCREDS_HOST_DIR:-/awscreds}` mounts at `/awscreds`. It holds one `<name>_<account id>/creds.json` per account: STS credentials that a host process refreshes.
- `${AWSPROFILES_HOST_DIR:-./profiles}` mounts at `/awsprofiles`. Its `config` file is a standard AWS config file with one profile per account, for example an EC2 instance profile assuming a role in each account. Start from `profiles/config.example`. On EC2, set the instance's IMDSv2 hop limit to 2 so the container can reach instance metadata.

Extra masking patterns go in `catalogs/*.json` (nonnymizer catalog format). They are copied into the image at `/catalogs`, so run `make up` again (it rebuilds) after changing them. `catalogs/person-name-fields.json` masks JSON `"name"` values.

Attach the agent container to the `aws-mcp-agents` network only. That network has no route to the internet, so AWS is reachable only through the proxy.

## Agent setup

1. Connect the agent's MCP client to `http://aws-mcp:8000/mcp`, for example:
   ```bash
   claude mcp add --transport http aws http://aws-mcp:8000/mcp
   ```
2. Call `list_accounts`. Write its `aws_config` output to `~/.aws/config` and its `aws_credentials` output to `~/.aws/credentials`.
3. Call AWS as usual, naming the account as the profile:

```bash
aws --profile innocraftnonprod s3 cp s3://bucket/app.log -
aws --profile innocraftnonprod logs filter-log-events --log-group-name /app/x --filter-pattern '"user1@example.com"'
```

```python
boto3.Session(profile_name="innocraftnonprod").client("athena").get_query_results(QueryExecutionId=qid)
```

Synthetic values from masked responses can be used in later Logs and Athena requests. The proxy swaps them back to the real values before sending the request to AWS.

## Develop

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt './vendor/nonnymizer[ner]' pytest \
  https://github.com/explosion/spacy-models/releases/download/en_core_web_md-3.8.0/en_core_web_md-3.8.0-py3-none-any.whl
.venv/bin/python -m pytest -q
AWSCREDS_DIR=/awscreds PROXY_URL=http://127.0.0.1:8080 .venv/bin/python server.py
```
