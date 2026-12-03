# aws-mcp specification

## Purpose

An LLM agent runs in its own container. It must call AWS in several accounts using the unmodified `aws` CLI, boto3, or any other AWS SDK. Three rules apply:

- The agent never holds real AWS credentials.
- Personal data in data-bearing responses is masked with [nonnymizer](https://github.com/krezreb/nonnymizer) before the agent sees it.
- The agent can list the accounts it may use and pick one per call.

aws-mcp is one Docker container. It runs two listeners:

| Port | Role |
| - | - |
| 8080 | SigV4 re-signing proxy for AWS API calls; an unsigned `GET /` returns `setup.sh`, which writes the same profiles as `list_accounts` |
| 8000 | MCP server (streamable HTTP at `/mcp`) with `list_accounts` and `list_notmasked` tools |

Neither listener has authentication. Only containers on the same private Docker network can reach them.

## How the agent calls AWS

The agent writes the config returned by `list_accounts` to `~/.aws/config` and `~/.aws/credentials`:

```ini
# ~/.aws/config
[profile innocraftnonprod]
region = eu-central-1
endpoint_url = http://aws-mcp:8080
s3 =
  multipart_threshold = 2MB

# ~/.aws/credentials
[innocraftnonprod]
aws_access_key_id = innocraftnonprod
aws_secret_access_key = unused
```

The agent's code then runs unchanged, selecting an account by profile:

```bash
aws --profile innocraftnonprod s3 cp s3://bucket/app.log -
```

```python
boto3.Session(profile_name="innocraftnonprod").client("logs").filter_log_events(...)
```

The config has no `[default]` profile, so every call must name an account.

Two botocore behaviours make this work without a TLS man-in-the-middle:

- With a custom `endpoint_url`, botocore uses S3 path-style addressing (`/bucket/key`).
- Over plain `http://`, botocore signs the full payload. It does not use aws-chunked or trailer-checksum encoding, so the proxy never has to decode signed chunk streams.

## Proxy behaviour

For each request:

1. **Identify.** Parse the SigV4 `Authorization` credential scope, `Credential=<access key id>/<date>/<region>/<service>/aws4_request`. The access key ID is the account name. The incoming signature is not checked. Presigned URLs are not supported.
2. **Look up the account.** An unknown name returns 403 with the list of valid names.
3. **Deny.** Calls that hand out AWS credentials or return streams that cannot be masked are refused with 403:
   - `sts:AssumeRole*`, `sts:AssumeRoot`, `sts:GetSessionToken`, `sts:GetFederationToken`
   - `iam:CreateAccessKey`, `sso:GetRoleCredentials`, `cognito-identity:GetCredentialsForIdentity`
   - `logs:StartLiveTail`, `logs:GetLogObject`
4. **Unmask the request.** For CloudWatch Logs and Athena requests, synthetic values the agent saw in earlier masked responses are replaced with the real values. The agent can then filter or query on them.
5. **Sign again.** Strip the incoming signature headers. Sign the request with the account's real credentials (`S3SigV4Auth` for S3, `SigV4Auth` for the rest). Send it to the real AWS endpoint, which botocore's endpoint data resolves from the signing name and region. For global services such as IAM, the signing region comes from the endpoint's credential scope.
6. **Mask the response** (see below). Everything else streams back unchanged.

Errors the proxy produces itself use the protocol's error shape:

- A JSON `{"__type", "message"}` body when the request had `X-Amz-Target` or a JSON content type.
- An S3 `<Error>` body for S3.
- An `<ErrorResponse><Error>` body otherwise.

## Masking

### What is masked

| Call | Format |
| - | - |
| S3 `GetObject` body, text only | by key extension: `.json` json, `.jsonl`/`.ndjson` jsonl, `.yaml`/`.yml` yaml, otherwise text |
| Logs `GetLogEvents`, `FilterLogEvents`, `GetQueryResults`, `GetLogRecord` | json |
| Athena `GetQueryResults` | json |

Nothing else is masked. That includes URLs, S3 listings, object keys, and metadata or control-plane responses.

### How

- One long-lived `nonnymizer.Engine` serves every account, with `mask_keys=True`. It uses nonnymizer's built-in PII and credential catalogs, plus every `*.json` catalog in `CATALOG_DIR` (default `/catalogs`). The image copies the repository's `catalogs/` folder there, so the catalogs never depend on a host mount, and editing them takes a rebuild. Extra catalogs use nonnymizer's catalog format.
- The image runs Python 3.14 with spaCy, thinc and numpy pinned to the versions the tests use. NER scores borderline names close to its threshold, so other library versions can flip a name between masked and unmasked.
- `MASK_MODE` picks the replacement style:
  - `synthetic` uses realistic fake values. Each real value gets its own fake value, so the agent can count, compare and reuse them.
  - `placeholder` uses fixed markers such as `__EMAIL_ADDRESS__`. Every email becomes the same marker, so the reverse map does nothing.
  - `numbered` (the default) uses `__EMAIL_ADDRESS_1__`, `__FULL_NAME_2__` and so on. The same number always means the same real value, so the reverse map swaps them back like synthetic values. aws-mcp builds these from each category's placeholder template; a template that an extra catalog already numbers with `{n}` is kept.
  - Credentials always become `__CREDENTIAL__` and are never numbered. Otherwise the reverse map could put a real secret into a query whose result echoes it back in a form detection misses.
- Person names in any text are found by nonnymizer's spaCy NER (`NER_MODEL`, default `en_core_web_md`, with `NER_CASE=lower`). This needs the `names-ner` branch of nonnymizer, which the submodule tracks. Setting `NER_MODEL=` (empty) disables NER. If spaCy or the model is missing, startup fails instead of masking less. For `en_core_web_trf`, set `NER_CASE=title` and install a CPU build of torch.
- `catalogs/person-name-fields.json` masks the value of every JSON `"name"` field as a person name, because nonnymizer's built-in patterns cannot find bare names. Other fields, such as `domain`, are left alone.
- Replacements are consistent for the life of the process. The same real value always gets the same synthetic value.
- Top-level JSON fields whose name ends in `token` (`nextToken`, `nextForwardToken`, `NextToken`, ...) are kept unmasked. nonnymizer would otherwise rewrite opaque pagination tokens and break paging.
- If nonnymizer cannot mask a response safely (strict mode stops, or the parse fails twice), the proxy returns 403. It never sends the unmasked body.
- A structured format that fails to parse is retried as `text` before the proxy fails closed.

### S3 object bodies

- The proxy reads the first 8 KiB to sniff the content. Valid UTF-8 with no NUL byte counts as text.
- **Binary objects stream through unmasked.**
- **Text objects:**
  - They are masked in full and returned with a new `Content-Length`.
  - `x-amz-checksum-*`, `Content-MD5` and `Content-Range` headers are removed.
  - A text object larger than `MASK_MAX_BYTES` (default 2 MiB) returns 403. With NER, masking runs at about 45 KiB/s, so 2 MiB finishes inside the SDKs' default 60 s read timeout. A slower response makes the client time out and retry, which queues the same work again.
  - A ranged or `partNumber` GET of a text object returns 403, because masking changes byte offsets. A range that covers the whole object is allowed: `aws s3 cp s3://b/k -` sends `Range: bytes=0-`. The generated config sets the CLI `multipart_threshold` to the same size, so `aws s3 cp` never sends ranged GETs for objects the proxy can mask.
- Objects stored with a `Content-Encoding` (for example gzip) are decoded before sniffing and returned decoded.

### Unmasked exceptions

`DONOTMASK_FILE` (default `/config/donotmask.yaml`, host `~/.config/aws-mcp/donotmask.yaml`) lists S3 `bucket/key` globs (`s3`) and log group globs (`log_groups`) whose responses pass through unmasked. Each rule is a glob or `{pattern, accounts}`. Globs are translated with `glob.translate(recursive=True, include_hidden=True)`: `*` stays within a `/` segment, `**` crosses segments. Log groups are matched for `GetLogEvents` and `FilterLogEvents` from the request's `logGroupName` or `logGroupIdentifier` (name or ARN). A missing file exempts nothing. A malformed file fails startup; one that breaks later exempts nothing (fail closed) and logs a warning. See README for the format.

### Reverse map

nonnymizer's `Engine.replacer.mapping` holds `(mode, category, real) -> replacement`. It stores only replacements that are unique per real value: synthetic values and numbered placeholders. So the map can be inverted. Fixed placeholders such as `__EMAIL_ADDRESS__` or `__CREDENTIAL__` are not stored and are never reversed. Values are replaced only when they stand as whole tokens. The map lives in memory, so a restart makes synthetic values from earlier responses meaningless.

## Credentials

Accounts come from two sources. Both are read again on every `list_accounts` call and every request, so adding an account needs no restart. When both sources define the same name, the `/awscreds` directory wins.

### STS credential directories

The container mounts the host's credential directory read-only at `/awscreds` (`AWSCREDS_DIR`). Each account is one directory, `/awscreds/<name>_<account id>/`, containing:

- `creds.json`: credentials in `credential_process` version 1 format (`AccessKeyId`, `SecretAccessKey`, `SessionToken`, `Expiration`). A host process keeps it fresh. The proxy reads it on every request, so it needs no refresh logic of its own.
- `config`: an AWS config file. Its `region` is the default region shown for the account.

### AWS config profiles (instance profile)

The container mounts a directory read-only at `/awsprofiles`. Its `config` file (`AWS_PROFILES_FILE`, default `/awsprofiles/config`) is a standard AWS config file.

- Every profile that names an account becomes an account. A profile names an account through `aws_account_id`, `sso_account_id`, or the account ID in `role_arn`.
- botocore resolves each profile's credentials and refreshes them, so any profile type it supports works: `role_arn` with `credential_source = Ec2InstanceMetadata` (an instance profile), SSO, `credential_process`, or static keys.
- A profile with no credential settings falls back to the instance or ECS task role. Environment-variable credentials are never used for a named profile.
- The shared credentials file is not read.
- Credentials are resolved off the event loop. Each profile keeps one botocore session, so a profile edited in place needs a restart.
- On EC2, the container reaches instance metadata only when the instance's IMDSv2 hop limit is 2 or more.
- See `profiles/config.example`.

## MCP

The MCP server has two tools. `list_accounts` returns:

- `accounts`: `[{name, account_id, region}]`
- `aws_config` and `aws_credentials`: file contents ready to write, as shown above. The endpoint is `PROXY_URL` (default `http://aws-mcp:8080`).

`list_notmasked(account=None)` returns `{s3: [globs], log_groups: [globs]}` from `DONOTMASK_FILE`: the rules that apply to `account`, or every rule when it is omitted. It reads the file on each call and returns an error if the file is invalid.

## Configuration

| Variable | Default | Meaning |
| - | - | - |
| `AWSCREDS_DIR` | `/awscreds` | credential directory |
| `AWS_PROFILES_FILE` | `/awsprofiles/config` | AWS config file with account profiles |
| `CATALOG_DIR` | `/catalogs` | extra nonnymizer catalogs (`*.json`) |
| `MASK_MODE` | `numbered` | `synthetic`, `placeholder` or `numbered` replacements |
| `NER_MODEL` | `en_core_web_md` | spaCy model for person names; empty disables NER |
| `NER_CASE` | `lower` | case the NER model sees: `none`, `lower` or `title` |
| `PROXY_URL` | `http://aws-mcp:8080` | endpoint written into generated agent config |
| `MASK_MAX_BYTES` | `2097152` | largest text object masked |
| `DONOTMASK_FILE` | `/config/donotmask.yaml` | operator exceptions: S3 paths and log groups left unmasked |

## Known limits

- NER throughput (about 45 KiB/s with `en_core_web_md`) bounds masked response size. A Logs page is at most 1 MB (about 25 s). A Logs Insights `GetQueryResults` with many large rows can still exceed the client's 60 s read timeout. If that happens, lower the query's `limit`.
- Masking does not hold against an adversarial agent. An Athena or Logs Insights query can transform personal data so that detection misses it, for example `reverse(email)`. This is true with or without the reverse map.
- Compressed S3 objects stored without `Content-Encoding` (for example `.gz` log exports) count as binary and pass through unmasked.
- Request bodies are buffered in memory. CLI multipart parts are 8 MB, but a single very large PutObject uses that much memory.
- Services whose endpoint prefix differs from their signing name (for example `sagemaker-runtime`, `iot-data`) are not routed correctly.
- One global lock serialises masking, and the reverse map grows without bound.

## Deployment

`compose.yaml` runs aws-mcp on an `internal: true` network. An agent container that joins only that network cannot reach AWS directly, so its only path to AWS is the proxy.
