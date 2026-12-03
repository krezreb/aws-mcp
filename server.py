"""aws-mcp: SigV4 re-signing proxy that masks PII with nonnymizer, plus an MCP server listing accounts. See SPEC.md."""
import asyncio
import codecs
import glob
import json
import os
import re
import shlex
import threading
from pathlib import Path
from urllib.parse import parse_qs
from xml.sax.saxutils import escape

import anyio
import botocore.session
import httpx
import uvicorn
import yaml
from botocore.auth import S3SigV4Auth, SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.configloader import load_config
from botocore.credentials import Credentials
from botocore.loaders import Loader
from botocore.regions import EndpointResolver
from mcp.server.mcpserver import MCPServer
from nonnymizer import Catalog, Config, Engine
from nonnymizer.catalog import DEFAULT_PATH
from nonnymizer.ner import SpacyNER
from starlette.applications import Starlette
from starlette.background import BackgroundTask
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route

CREDS_DIR = Path(os.environ.get("AWSCREDS_DIR", "/awscreds"))
PROFILES_FILE = Path(os.environ.get("AWS_PROFILES_FILE", "/awsprofiles/config"))
PROXY_URL = os.environ.get("PROXY_URL", "http://aws-mcp:8080")
MASK_MAX_BYTES = int(os.environ.get("MASK_MAX_BYTES", 2 << 20))  # NER masks ~45 KiB/s: 2 MiB stays under the 60 s SDK read timeout
CATALOG_DIR = Path(os.environ.get("CATALOG_DIR", "/catalogs"))
DONOTMASK_FILE = Path(os.environ.get("DONOTMASK_FILE", "/config/donotmask.yaml"))  # operator exceptions, see donotmask.example.yaml
NER_MODEL = os.environ.get("NER_MODEL", "en_core_web_md")  # spaCy model for person names; empty disables NER
NER_CASE = os.environ.get("NER_CASE", "lower")  # nonnymizer bench: lower for en_core_web_md, title for en_core_web_trf
# synthetic (realistic fakes), placeholder (__EMAIL_ADDRESS__) or numbered (__EMAIL_ADDRESS_1__, one number per value)
MASK_MODE = os.environ.get("MASK_MODE", "numbered")
if MASK_MODE not in ("synthetic", "placeholder", "numbered"):
    raise SystemExit(f"MASK_MODE must be synthetic, placeholder or numbered, not {MASK_MODE!r}")

DENY = {
    ("sts", a) for a in ("AssumeRole", "AssumeRoleWithSAML", "AssumeRoleWithWebIdentity", "AssumeRoot",
                         "GetSessionToken", "GetFederationToken")
} | {("iam", "CreateAccessKey"), ("sso", "GetRoleCredentials"), ("cognito-identity", "GetCredentialsForIdentity"),
     ("logs", "StartLiveTail"), ("logs", "GetLogObject")}
MASK_OPS = {("logs", "GetLogEvents"), ("logs", "FilterLogEvents"), ("logs", "GetQueryResults"),
            ("logs", "GetLogRecord"), ("athena", "GetQueryResults")}
UNMASK_SERVICES = {"logs", "athena"}
LOG_GROUP_OPS = {"GetLogEvents", "FilterLogEvents"}  # masked logs calls whose request names the log group
# headers the client signed or that the hop owns; everything else is forwarded and re-signed
DROP_REQ = {"host", "authorization", "x-amz-date", "x-amz-security-token", "x-amz-content-sha256", "content-length",
            "connection", "transfer-encoding", "expect"}
DROP_RESP = {"connection", "transfer-encoding", "keep-alive"}
SCOPE = re.compile(r"Credential=([^/,\s]+)/\d{8}/([^/]+)/([^/]+)/aws4_request")
FORMATS = {"json": "json", "jsonl": "jsonl", "ndjson": "jsonl", "yaml": "yaml", "yml": "yaml"}

SETUP_SH = (Path(__file__).parent / "setup.sh").read_text()
SAFE = re.compile(r"[\w.-]+")  # account names, regions and ids that are safe to put into the setup script

_resolver = EndpointResolver(Loader().load_data("endpoints"))


class FastNER:
    """Wraps SpacyNER to skip work nonnymizer's layer walk makes redundant or that spaCy cannot do:
    texts without letters, whole JSON documents (their string values are scanned as their own layers), and texts
    over spaCy's length limit, which are split at whitespace into pieces of at most NER_PIECE characters."""
    NER_PIECE = 50_000

    def __init__(self, ner):
        self.ner = ner

    @staticmethod
    def _json_doc(t):
        if t[:1] not in "{[":
            return False
        try:
            json.loads(t)
            return True
        except ValueError:
            return False

    def find(self, texts):
        out, jobs = [[] for _ in texts], []  # jobs: (text index, piece offset, piece)
        for i, t in enumerate(texts):
            if not any(c.isalpha() for c in t) or self._json_doc(t.strip()):
                continue
            start = 0
            while start < len(t):
                end = len(t) if len(t) - start <= self.NER_PIECE else (t.rfind(" ", start, start + self.NER_PIECE) + 1 or start + self.NER_PIECE)
                jobs.append((i, start, t[start:end]))
                start = end
        for (i, off, _), spans in zip(jobs, self.ner.find([p for _, _, p in jobs])):
            out[i] += [(s + off, e + off) for s, e in spans]
        return out


def load_engine(catalog_dir, ner_model=NER_MODEL, ner_case=NER_CASE, mode=MASK_MODE):
    """nonnymizer with its built-in PII and credential catalogs, every extra catalog *.json in catalog_dir, and spaCy
    person-name NER unless ner_model is empty. A missing spaCy or model fails startup rather than masking less."""
    extra = sorted(catalog_dir.glob("*.json"))
    ner = FastNER(SpacyNER(ner_model, case=ner_case)) if ner_model else None
    catalog = Catalog.load([DEFAULT_PATH, *extra], credentials=True)
    if mode == "numbered":
        # __X__ -> __X_{n}__ for every category. Credentials stay a fixed __CREDENTIAL__: numbering them would let the
        # reverse map put a real secret into a request the agent writes (e.g. an Athena query that echoes it back).
        tpls = catalog.templates["placeholder"]
        for cat in catalog.categories:
            tpl = tpls.get(cat) or f"__{cat.upper()}__"
            if cat != "credential" and "{n}" not in tpl:
                tpls[cat] = tpl[:-2] + "_{n}__" if tpl.endswith("__") else tpl + "_{n}"
    replace = "synthetic" if mode == "synthetic" else "placeholder"
    return Engine(catalog, config=Config(mask_keys=True, replace=replace), ner=ner)


def load_unmasked(path):
    """{kind: [(regex, accounts or None, glob)]} for kinds s3 (bucket/key) and log_groups; {} when the file is missing.
    Globs: * and ? stay within one / segment, ** crosses segments. Raises on anything malformed."""
    if not path.is_file():
        return {}
    doc = yaml.safe_load(path.read_text()) or {}
    if not isinstance(doc, dict) or set(doc) - {"s3", "log_groups"}:
        raise ValueError(f"{path}: top-level keys must be s3 and log_groups")
    out = {}
    for kind, rules in doc.items():
        if not isinstance(rules, list | None):
            raise ValueError(f"{path}: {kind} must be a list")
        out[kind] = []
        for r in rules or []:
            r = {"pattern": r} if isinstance(r, str) else r
            accts = r.get("accounts") if isinstance(r, dict) else None
            if (not isinstance(r, dict) or set(r) - {"pattern", "accounts"} or not isinstance(r.get("pattern"), str)
                    or not (accts is None or isinstance(accts, list) and all(isinstance(a, str) for a in accts))):
                raise ValueError(f"{path}: bad {kind} rule {r!r}: want a glob or {{pattern: glob, accounts: [names]}}")
            rx = re.compile(glob.translate(r["pattern"], recursive=True, include_hidden=True, seps="/"))
            out[kind].append((rx, None if accts is None else set(accts), r["pattern"]))
    return out


def unmasked(kind, name, account):
    """True when an operator exception exempts this S3 bucket/key or log group from masking. Re-reads the file so
    edits apply without a restart; a file that stopped parsing exempts nothing (fail closed)."""
    if not name:
        return False
    try:
        rules = load_unmasked(DONOTMASK_FILE)
    except Exception as e:
        print(f"aws-mcp: masking everything, {e}", flush=True)
        return False
    return any(rx.fullmatch(name) and (accts is None or account in accts) for rx, accts, _ in rules.get(kind, ()))


def log_group(body):
    """Log group name from a GetLogEvents/FilterLogEvents JSON request (logGroupName, or logGroupIdentifier as name or ARN)."""
    try:
        doc = json.loads(body)
    except ValueError:
        return None
    g = (doc.get("logGroupName") or doc.get("logGroupIdentifier") or "") if isinstance(doc, dict) else ""
    return g.split(":log-group:", 1)[-1].removesuffix(":*") if g.startswith("arn:") else g


try:
    load_unmasked(DONOTMASK_FILE)
except Exception as e:
    raise SystemExit(f"invalid {DONOTMASK_FILE}: {e}")
_engine = load_engine(CATALOG_DIR)
_lock = threading.Lock()  # ponytail: global lock + unbounded in-memory map; per-account engines if throughput matters
_http = httpx.AsyncClient(timeout=httpx.Timeout(60, read=300))


def accounts():
    """{name: {account_id, region, dir | profile}}: /awscreds/<name>_<account id>/ dirs, then AWS config profiles
    (instance profile, SSO, credential_process, ...) that name an account. A creds dir wins on a name clash."""
    out = {}
    for d in sorted(CREDS_DIR.glob("*_*/")):
        if not (d / "creds.json").exists():
            continue
        name, _, acct = d.name.rpartition("_")
        cfg = d / "config"
        m = re.search(r"^region\s*=\s*(\S+)", cfg.read_text(), re.M) if cfg.exists() else None
        out[name] = {"account_id": acct, "dir": d, "region": m.group(1) if m else "us-east-1"}
    profiles = load_config(str(PROFILES_FILE))["profiles"] if PROFILES_FILE.is_file() else {}
    for name, p in profiles.items():
        acct = p.get("aws_account_id") or p.get("sso_account_id") or (p.get("role_arn") or "::::").split(":")[4]
        if acct:
            out.setdefault(name, {"account_id": acct, "profile": name, "region": p.get("region", "us-east-1")})
    return out


_sessions = {}  # ponytail: one botocore session per profile, never evicted; restart to pick up an edited profile


def credentials(acct):
    """Frozen credentials. Blocking (file read, or botocore AssumeRole/IMDS refresh): call off the event loop."""
    if "dir" in acct:
        c = json.loads((acct["dir"] / "creds.json").read_text())
        return Credentials(c["AccessKeyId"], c["SecretAccessKey"], c.get("SessionToken"))
    s = _sessions.get(acct["profile"])
    if s is None:
        s = botocore.session.Session(profile=acct["profile"])
        s.set_config_variable("config_file", str(PROFILES_FILE))
        s.set_config_variable("credentials_file", os.devnull)
        _sessions[acct["profile"]] = s
    creds = s.get_credentials()
    if creds is None:
        raise RuntimeError(f"profile {acct['profile']!r} resolved no credentials")
    return creds.get_frozen_credentials()


def endpoint(service, region):
    """(host, signing region). ponytail: signing name used as endpoint prefix; map the exceptions if one is needed."""
    ep = _resolver.construct_endpoint(service, region) or {}
    host = ep.get("hostname") or f"{service}.{region}.amazonaws.com"
    return host, ep.get("credentialScope", {}).get("region", region)


def action(headers, query, body):
    if t := headers.get("x-amz-target"):
        return t.rsplit(".", 1)[-1]
    if a := query.get("Action"):
        return a[0]
    if "x-www-form-urlencoded" in headers.get("content-type", ""):
        return (parse_qs(body.decode("utf-8", "replace")).get("Action") or [""])[0]
    return ""


def get_object_key(method, service, path, query):
    """bucket/key when this is an S3 GetObject (path-style), else None."""
    if service != "s3" or method != "GET":
        return None
    _, _, key = path.lstrip("/").partition("/")
    if not key or query.get("x-id", ["GetObject"]) != ["GetObject"]:
        return None
    ok = all(k in ("versionId", "x-id", "partNumber") or k.startswith("response-") for k in query)
    return path.lstrip("/") if ok else None


def is_text(head):
    if b"\0" in head:
        return False
    try:
        codecs.getincrementaldecoder("utf-8")().decode(head, final=False)
        return True
    except UnicodeDecodeError:
        return False


def whole(content_range):
    """True when a 206 Content-Range covers the whole object (`aws s3 cp s3://b/k -` sends Range: bytes=0-)."""
    m = re.fullmatch(r"bytes 0-(\d+)/(\d+)", content_range.strip())
    return bool(m) and int(m.group(1)) + 1 == int(m.group(2))


def mask(text, fmt):
    """Masked text, or None when nonnymizer cannot mask it safely (caller fails closed)."""
    with _lock:
        for f in dict.fromkeys((fmt, "text")):
            try:
                out, _ = _engine.mask_text(text, f)
            except Exception:  # parse error in a structured format: retry as text
                out = None
            if out is not None:
                return out
    return None


def mask_api(text):
    """Mask a JSON API response, keeping top-level pagination tokens (nextToken, nextForwardToken, ...) intact."""
    doc = json.loads(text)
    keep = {k: doc.pop(k) for k in list(doc) if k.lower().endswith("token")}
    out = mask(json.dumps(doc), "json")
    return None if out is None else json.dumps({**json.loads(out), **keep})


def unmask(text):
    """Swap replacement values from earlier masked responses back to real ones (JSON-escaped, whole tokens only).
    nonnymizer stores only unique replacements: synthetic values and {n}-numbered placeholders, not fixed ones."""
    with _lock:
        inv = {new: real for (_, _, real), new in _engine.replacer.mapping.items()}
    if not inv:
        return text
    # ponytail: regex rebuilt per request, O(map size); cache by map length if it gets slow
    alts = "|".join(map(re.escape, sorted(inv, key=len, reverse=True)))
    rx = re.compile(rf"(?<![\w.@])({alts})(?![\w@]|\.\w)")
    return rx.sub(lambda m: json.dumps(inv[m.group(1)])[1:-1], text)


def error(req_headers, service, status, code, msg):
    if "x-amz-target" in req_headers or "json" in req_headers.get("content-type", ""):
        return Response(json.dumps({"__type": code, "message": msg}), status, media_type="application/x-amz-json-1.1")
    body = f"<Error><Code>{code}</Code><Message>{escape(msg)}</Message></Error>"
    if service != "s3":
        body = f"<ErrorResponse>{body}</ErrorResponse>"
    return Response(body, status, media_type="text/xml")


def resp_headers(up, drop=()):
    return {k: v for k, v in up.headers.items()
            if k not in DROP_RESP and k not in drop and not k.startswith("x-amz-checksum-")}


def setup_script():
    """setup.sh with the current accounts, for humans: curl -s http://aws-mcp:8080 | sh"""
    lines = "\n".join(f"{n} {a['region']} {a['account_id']}" for n, a in accounts().items()
                      if all(SAFE.fullmatch(v) for v in (n, a["region"], a["account_id"])))
    return (f"ACCOUNTS={shlex.quote(lines)}\nPROXY_URL={shlex.quote(PROXY_URL)}\n"
            f"MULTIPART_THRESHOLD={MASK_MAX_BYTES >> 20}MB\n{SETUP_SH}")


async def proxy(request):
    h = request.headers
    query = parse_qs(request.url.query, keep_blank_values=True)
    m = SCOPE.search(h.get("authorization", ""))
    if not m:
        if request.method == "GET" and request.url.path == "/":  # curl -s http://aws-mcp:8080 | sh
            return Response(setup_script(), media_type="text/x-shellscript")
        return error(h, "", 403, "MissingAuthenticationToken", "SigV4 Authorization header required (presigned URLs unsupported)")
    name, region, service = m.groups()
    acct = accounts().get(name)
    if not acct:
        return error(h, service, 403, "InvalidClientTokenId", f"unknown account {name!r}; use one of {sorted(accounts())}")
    body = await request.body()
    op = action(h, query, body)
    if (service, op) in DENY:
        return error(h, service, 403, "AccessDenied", f"{service}:{op} is blocked by aws-mcp")
    if service in UNMASK_SERVICES and body:
        # off the event loop: unmask waits on the masking lock, which a long mask (NER on a big page) can hold
        body = (await anyio.to_thread.run_sync(unmask, body.decode("utf-8"))).encode("utf-8")

    host, sign_region = endpoint(service, region)
    raw_path = request.scope["raw_path"].decode("latin-1")
    qs = request.scope["query_string"].decode("latin-1")
    url = f"https://{host}{raw_path}" + (f"?{qs}" if qs else "")
    headers = {k: v for k, v in h.items() if k not in DROP_REQ}
    headers.setdefault("accept-encoding", "identity")
    aws_req = AWSRequest(method=request.method, url=url, data=body, headers=headers)
    try:
        creds = await anyio.to_thread.run_sync(credentials, acct)
    except Exception as e:
        return error(h, service, 403, "InvalidClientTokenId", f"no credentials for account {name!r}: {e}")
    (S3SigV4Auth if service == "s3" else SigV4Auth)(creds, service, sign_region).add_auth(aws_req)
    try:
        up = await _http.send(_http.build_request(request.method, url, headers=dict(aws_req.headers.items()),
                                                  content=body), stream=True)
    except httpx.HTTPError as e:
        return error(h, service, 502, "BadGateway", f"upstream {host}: {e}")
    close = BackgroundTask(up.aclose)

    exempt = service == "logs" and op in LOG_GROUP_OPS and unmasked("log_groups", log_group(body), name)
    if (service, op) in MASK_OPS and up.status_code == 200 and not exempt:
        text = (await up.aread()).decode("utf-8")
        await up.aclose()
        out = await anyio.to_thread.run_sync(mask_api, text)
        if out is None:
            return error(h, service, 403, "AccessDenied", "response could not be masked safely")
        return Response(out, 200, headers=resp_headers(up, {"content-length", "content-encoding", "x-amz-crc32"}))

    key = get_object_key(request.method, service, request.url.path, query)
    if key and up.status_code in (200, 206) and not unmasked("s3", key, name):
        return await s3_object(h, query, key, up, close)

    return StreamingResponse(up.aiter_raw(), up.status_code, headers=resp_headers(up), background=close)


async def s3_object(h, query, key, up, close):
    encoded = up.headers.get("content-encoding", "identity") != "identity"
    chunks, head = up.aiter_bytes(), b""  # decoded; Content-Encoding objects come back decoded
    async for c in chunks:
        head += c
        if len(head) >= 8192:
            break
    if not is_text(head):
        async def rest():
            yield head
            async for c in chunks:
                yield c
        drop = {"content-encoding", "content-length"} if encoded else set()
        return StreamingResponse(rest(), up.status_code, headers=resp_headers(up, drop), background=close)

    if up.status_code == 206 and not whole(up.headers.get("content-range", "")) or "partNumber" in query:
        await up.aclose()
        return error(h, "s3", 403, "AccessDenied", "ranged GET of a masked text object is unsupported; fetch it whole")
    data = bytearray(head)
    async for c in chunks:
        data += c
        if len(data) > MASK_MAX_BYTES:
            await up.aclose()
            return error(h, "s3", 403, "AccessDenied", f"text object larger than {MASK_MAX_BYTES} bytes cannot be masked")
    await up.aclose()
    out = await anyio.to_thread.run_sync(mask, data.decode("utf-8", "replace"), FORMATS.get(key.rsplit(".", 1)[-1].lower(), "text"))
    if out is None:
        return error(h, "s3", 403, "AccessDenied", "object could not be masked safely")
    drop = {"content-length", "content-encoding", "content-md5", "content-range"}
    return Response(out.encode("utf-8"), 200, headers=resp_headers(up, drop))


proxy_app = Starlette(routes=[Route("/{path:path}", proxy, methods=["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"])])
MASKED = {
    "synthetic": """replaced with synthetic values
  (user1@example.com, 10.0.0.1, fake names). Never present them as real data.
- Synthetic values can be reused in later Logs and Athena requests (filter patterns, queries); the proxy swaps them
  back to the real values. They match nothing in S3 keys or other services.""",
    "placeholder": """replaced with placeholders
  such as __EMAIL_ADDRESS__, __IP4_ADDRESS__ or __FULL_NAME__. The same placeholder stands for different real values,
  so do not count, compare or reuse them in later requests.""",
    "numbered": """replaced with numbered
  placeholders such as __EMAIL_ADDRESS_1__ or __FULL_NAME_2__. The same number always means the same real value.
- Numbered placeholders can be reused in later Logs and Athena requests (filter patterns, queries); the proxy swaps
  them back to the real values. They match nothing in S3 keys or other services. __CREDENTIAL__ is never numbered.""",
}[MASK_MODE]
def _ops(pairs):
    return ", ".join(f"{svc}:{op}" for svc, op in sorted(pairs))


GUIDE = f"""AWS access through a masking proxy.
Setup: call list_accounts, write aws_config to ~/.aws/config and aws_credentials to ~/.aws/credentials, then use the
aws CLI or boto3 with --profile <name> / boto3.Session(profile_name=<name>). There is no default profile.
Rules:
- PII in S3 text object bodies, CloudWatch Logs events and Athena query results is {MASKED}
- Fetch text objects whole: aws s3 cp or get_object. Ranged or multipart GETs of text objects get 403 (boto3
  download_file splits objects over 8 MB). Text objects over {MASK_MAX_BYTES >> 20} MB cannot be read.
- Masked calls, and only these: s3:GetObject (UTF-8 text bodies), {_ops(MASK_OPS)}.
- Everything else passes through UNMASKED and may contain real PII: binary S3 objects (gz, parquet, pdf, images),
  S3 listings, keys, tags and metadata, Logs and Athena describe/list/start calls, and every other service (DynamoDB
  items, SQS/SNS messages, Secrets Manager and SSM values, Lambda environment variables, EC2 user data, tags, ...).
  Prefer the masked calls for reading data, and do not repeat personal data from unmasked responses.
- Blocked (403): {_ops(DENY)}. They return credentials or unmaskable streams. Presigned URLs do not work.
- The operator may exempt some S3 paths and log groups from masking: data from those is real. list_notmasked
  shows which.
- A proxy restart invalidates replacement values from earlier responses; re-read the data."""

mcp = MCPServer("aws-mcp", instructions=GUIDE)


@mcp.tool(description="List AWS accounts available through the aws-mcp proxy and the AWS config files to write.\n\n" + GUIDE)
def list_accounts() -> dict:
    accts = accounts()
    config = "".join(f"[profile {n}]\nregion = {a['region']}\nendpoint_url = {PROXY_URL}\n"
                     f"s3 =\n  multipart_threshold = {MASK_MAX_BYTES >> 20}MB\n\n" for n, a in accts.items())
    creds = "".join(f"[{n}]\naws_access_key_id = {n}\naws_secret_access_key = unused\n\n" for n in accts)
    return {"accounts": [{"name": n, "account_id": a["account_id"], "region": a["region"]} for n, a in accts.items()],
            "aws_config": config, "aws_credentials": creds}


@mcp.tool(description="List the S3 bucket/key globs and log groups whose data aws-mcp returns UNMASKED (real values) "
                      "in one account, or in every account when account is omitted. Globs: * and ? stay within one / "
                      "segment, ** crosses segments.")
def list_notmasked(account: str | None = None) -> dict:
    rules = load_unmasked(DONOTMASK_FILE)
    return {kind: [g for _, accts, g in rules.get(kind, ()) if accts is None or account is None or account in accts]
            for kind in ("s3", "log_groups")}


async def main():
    servers = [uvicorn.Server(uvicorn.Config(proxy_app, host="0.0.0.0", port=8080)),
               uvicorn.Server(uvicorn.Config(mcp.streamable_http_app(host="0.0.0.0"), host="0.0.0.0", port=8000))]
    await asyncio.gather(*(s.serve() for s in servers))


if __name__ == "__main__":
    asyncio.run(main())
