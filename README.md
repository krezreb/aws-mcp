# aws-mcp

aws-mcp lets an LLM agent in another container call AWS in several accounts with the normal `aws` CLI or boto3. The agent never holds real credentials. Personal data in S3 object bodies, CloudWatch Logs events and Athena query results is masked with [nonnymizer](https://github.com/krezreb/nonnymizer).

- Port 8080: SigV4 re-signing proxy. The agent points `endpoint_url` here.
- Port 8000: MCP server at `/mcp`, with two tools: `list_accounts`, and `list_notmasked`, which shows the unmasked exceptions.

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

Accounts come from `~/.local/awstempcreds` on the host, which `compose.yaml` mounts read-only at `/awscreds`. It holds one `<name>_<account id>/` folder per account, with STS credentials in `creds.json` that a host process refreshes. The account name is the part before `_`. Run `make up` as the user that owns that folder: with `sudo`, `~` points at root's home and the mount comes up empty.

Instance profile accounts (an AWS config file with one profile per account, for example an EC2 instance profile assuming a role in each account) are supported but not mounted by default. To use them, add a volume holding a `config` file at `/awsprofiles`, for example `- ./profiles:/awsprofiles:ro`, starting from `profiles/config.example`. On EC2, set the instance's IMDSv2 hop limit to 2 so the container can reach instance metadata.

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
aws --profile innocraftnonprod logs filter-log-events --log-group-name /app/x --filter-pattern '"__EMAIL_ADDRESS_1__"'
```

```python
boto3.Session(profile_name="innocraftnonprod").client("athena").get_query_results(QueryExecutionId=qid)
```

Humans in an agent container can write the same profiles without MCP. The proxy serves a setup script on `GET /`:

```bash
curl -s --noproxy aws-mcp http://aws-mcp:8080 | sh                          # asks which accounts on a terminal, else installs all
curl -s --noproxy aws-mcp http://aws-mcp:8080 | sh -s -- innocraftnonprod   # only these accounts
```

The script replaces profiles with the same name and keeps the others. `make up` prints both setup commands.

Masked values from responses (numbered placeholders, or synthetic values with `MASK_MODE=synthetic`) can be used in later Logs and Athena requests. The proxy swaps them back to the real values before sending the request to AWS.

## What is masked

Masking applies only to the calls listed as masked below. Everything else passes through unchanged, so treat every other response as raw data.

### Masked with nonnymizer

| Service | Operation | What is masked | Notes |
| - | - | - | - |
| S3 | `GetObject` (`aws s3 cp`, `get_object`) | object body, if it is UTF-8 text | Format is chosen by key extension: `.json`, `.jsonl`/`.ndjson`, `.yaml`/`.yml`, otherwise text. Objects stored with `Content-Encoding` (for example gzip) are decoded first. |
| CloudWatch Logs | `GetLogEvents` | event messages | |
| CloudWatch Logs | `FilterLogEvents` | event messages | |
| CloudWatch Logs | `GetQueryResults` (Logs Insights) | every result field | |
| CloudWatch Logs | `GetLogRecord` | the log record | |
| Athena | `GetQueryResults` | every result cell | Results downloaded from the S3 output location are masked as S3 objects. |

In a masked response, every string is checked: emails, IP addresses, phone numbers, dates of birth, payment cards, IBANs, postal addresses, credentials, person names (spaCy NER), and JSON `"name"` fields (`catalogs/person-name-fields.json`). Top-level pagination tokens (`nextToken` and the like) are left intact.

### Masking limits on those calls

| Case | Result |
| - | - |
| Binary S3 object (zip, parquet, pdf, images; also `.gz` stored without `Content-Encoding`) | **passed through unmasked** |
| Text S3 object larger than `MASK_MAX_BYTES` (2 MiB) | refused with 403 |
| Ranged or `partNumber` GET of a text S3 object (multipart downloads, boto3 `download_file` above 8 MB) | refused with 403; a range covering the whole object is allowed |
| Response nonnymizer cannot mask safely | refused with 403, never sent unmasked |

### Unmasked exceptions

The operator can exempt S3 objects and log groups from masking in `~/.config/aws-mcp/donotmask.yaml` on the host (`AWS_MCP_CONFIG_DIR` overrides the folder). `compose.yaml` mounts the folder read-only at `/config`, so the agent cannot edit it. Start from `donotmask.example.yaml`:

```yaml
s3:                                    # bucket/key, for GetObject
  - static-assets-bucket/**
  - {pattern: "app-exports/public/*.csv", accounts: [innocraftnonprod]}
log_groups:                            # log group name, for GetLogEvents and FilterLogEvents
  - /aws/lambda/healthcheck-*
```

- Globs: `*` and `?` stay within one `/` segment, `**` crosses segments. A pattern must match the whole bucket/key or log group name. Globs work in the bucket name too.
- Quote patterns that start with `*`, `&`, `!`, `{`, `[` or `?`, for example `- "*-investigator-results/**"`. Unquoted, YAML reads a leading `*` as an alias and the file fails to parse.
- `accounts` limits a rule to those accounts. Without it the rule applies to every account.
- Matching responses pass through unmasked, with no size or range limits.
- The file is read again on every matching request, so edits apply without a restart. A file that is invalid at startup stops the proxy. A file that becomes invalid later exempts nothing until it is fixed, and the proxy logs a warning.
- Agents can see the rules with the MCP tool `list_notmasked` (optional `account` argument). It returns `{"s3": [globs], "log_groups": [globs]}`, read from the current file.
- Logs Insights and Athena `GetQueryResults` are always masked: those requests carry only a query id, not the log group or table.

### Not masked: passed through unchanged

Every other call is forwarded unchanged. Examples:

| Service | Calls |
| - | - |
| S3 | `ListBuckets`, `ListObjectsV2`, `HeadObject`, object keys and metadata, tags, bucket policies, `PutObject` and other writes |
| CloudWatch Logs | `DescribeLogGroups`, `DescribeLogStreams`, `StartQuery`, `DescribeQueries`, metric filters, subscriptions |
| Athena | `StartQueryExecution`, `GetQueryExecution`, `ListQueryExecutions`, catalogs and workgroups |
| STS | `GetCallerIdentity` |
| IAM, EC2, RDS, Lambda, DynamoDB, SQS, SNS, Secrets Manager, SSM, CloudWatch metrics, and all other services | every call |

So DynamoDB items, SQS and SNS messages, Secrets Manager and SSM parameter values, Lambda environment variables, EC2 user data and resource tags all reach the agent unmasked. To mask a call that isn't listed, add it to `MASK_OPS` in `server.py`.

### Blocked

These calls return 403 from the proxy:

| Service | Operations | Why |
| - | - | - |
| STS | `AssumeRole`, `AssumeRoleWithSAML`, `AssumeRoleWithWebIdentity`, `AssumeRoot`, `GetSessionToken`, `GetFederationToken` | would hand the agent real credentials that bypass the proxy |
| IAM | `CreateAccessKey` | same |
| SSO | `GetRoleCredentials` | same |
| Cognito Identity | `GetCredentialsForIdentity` | same |
| CloudWatch Logs | `StartLiveTail`, `GetLogObject` | streaming responses that cannot be masked |

Presigned URLs do not work through the proxy.

## Develop

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt './vendor/nonnymizer[ner]' pytest \
  https://github.com/explosion/spacy-models/releases/download/en_core_web_md-3.8.0/en_core_web_md-3.8.0-py3-none-any.whl
.venv/bin/python -m pytest -q
AWSCREDS_DIR=/awscreds PROXY_URL=http://127.0.0.1:8080 .venv/bin/python server.py
```
