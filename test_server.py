import json

from botocore.credentials import Credentials

import server


def test_scope_parsing():
    auth = ("AWS4-HMAC-SHA256 Credential=innocraftnonprod/20261124/eu-central-1/s3/aws4_request, "
            "SignedHeaders=host;x-amz-date, Signature=abc")
    assert server.SCOPE.search(auth).groups() == ("innocraftnonprod", "eu-central-1", "s3")


def test_endpoint_global_and_regional():
    assert server.endpoint("iam", "eu-central-1") == ("iam.amazonaws.com", "us-east-1")
    assert server.endpoint("logs", "eu-west-3") == ("logs.eu-west-3.amazonaws.com", "eu-west-3")


def test_action_and_deny():
    assert server.action({"x-amz-target": "Logs_20140328.StartLiveTail"}, {}, b"") == "StartLiveTail"
    form = {"content-type": "application/x-www-form-urlencoded; charset=utf-8"}
    assert server.action(form, {}, b"Action=AssumeRole&Version=2011-06-15") == "AssumeRole"
    assert ("sts", "AssumeRole") in server.DENY and ("sts", "GetCallerIdentity") not in server.DENY


def test_get_object_detection():
    assert server.get_object_key("GET", "s3", "/b/dir/k.json", {"x-id": ["GetObject"]}) == "b/dir/k.json"
    assert server.get_object_key("GET", "s3", "/b/k", {"versionId": ["1"]}) == "b/k"
    assert server.get_object_key("GET", "s3", "/b", {"list-type": ["2"]}) is None
    assert server.get_object_key("GET", "s3", "/b/k", {"tagging": [""]}) is None
    assert server.get_object_key("HEAD", "s3", "/b/k", {}) is None


def test_whole_range():
    assert server.whole("bytes 0-49/50")
    assert not server.whole("bytes 0-49/100") and not server.whole("bytes 10-49/50") and not server.whole("")


def test_is_text():
    assert server.is_text("héllo".encode()[:2])  # cut inside a multi-byte char is still text
    assert not server.is_text(b"PK\x03\x04\x00\x00")
    assert not server.is_text(b"\xff\xfe\xfa")


def test_mask_then_unmask_round_trip():
    real = "alice.roundtrip@corp.example.org"
    out = json.loads(server.mask(json.dumps({"events": [{"message": f"login {real}"}]}), "json"))
    synthetic = out["events"][0]["message"].split()[-1]
    assert synthetic != real
    req = json.dumps({"filterPattern": f'"{synthetic}"', "other": f"{synthetic}x"})
    back = json.loads(server.unmask(req))
    assert back["filterPattern"] == f'"{real}"' and back["other"] == f"{synthetic}x"  # whole tokens only


def test_mask_api_keeps_tokens():
    tok = "Bxkq6kVGFtq2y_MoigeqscPOdhXVbhiVtLoAmXb5jCrI7aBRZIa7cbNWBEu1tRhIUQ3ICbXBf0bKKrhWRP31K22sMMPcwNMtdYJUf"
    out = json.loads(server.mask_api(json.dumps({"events": [{"message": "x carol.tok@corp.example.org"}],
                                                 "nextToken": tok, "nextForwardToken": "f/1"})))
    assert out["nextToken"] == tok and out["nextForwardToken"] == "f/1"
    assert "carol.tok@corp.example.org" not in out["events"][0]["message"]


def test_mask_bad_json_falls_back_to_text():
    assert "bob.fallback@corp.example.org" not in server.mask("{not json bob.fallback@corp.example.org", "json")


def test_list_accounts(tmp_path, monkeypatch):
    d = tmp_path / "acme_123456789012"
    d.mkdir()
    (d / "creds.json").write_text("{}")
    (d / "config").write_text("[default]\nregion = eu-west-3\n")
    monkeypatch.setattr(server, "CREDS_DIR", tmp_path)
    r = server.list_accounts()
    assert r["accounts"] == [{"name": "acme", "account_id": "123456789012", "region": "eu-west-3"}]
    assert "[profile acme]" in r["aws_config"] and "aws_access_key_id = acme" in r["aws_credentials"]
    assert "Presigned URLs do not work" in server.mcp.instructions
    assert "logs:GetQueryResults" in server.GUIDE and "sts:AssumeRole" in server.GUIDE and "UNMASKED" in server.GUIDE


def test_profile_accounts(tmp_path, monkeypatch):
    cfg = tmp_path / "config"
    cfg.write_text("[profile prod]\nrole_arn = arn:aws:iam::111122223333:role/mcp\ncredential_source = Ec2InstanceMetadata\n"
                   "region = eu-west-1\n\n[profile static]\naws_account_id = 444455556666\n"
                   "aws_access_key_id = AKIASTATIC\naws_secret_access_key = s\n\n[profile base]\nregion = eu-west-1\n")
    monkeypatch.setattr(server, "CREDS_DIR", tmp_path / "none")
    monkeypatch.setattr(server, "PROFILES_FILE", cfg)
    a = server.accounts()
    assert a == {"prod": {"account_id": "111122223333", "profile": "prod", "region": "eu-west-1"},
                 "static": {"account_id": "444455556666", "profile": "static", "region": "us-east-1"}}
    assert server.credentials(a["static"]).access_key == "AKIASTATIC"


def test_resign_uses_real_key():
    from botocore.auth import SigV4Auth
    from botocore.awsrequest import AWSRequest
    r = AWSRequest(method="POST", url="https://logs.eu-west-3.amazonaws.com/", data=b"{}", headers={})
    SigV4Auth(Credentials("AKIAREAL", "secret", "tok"), "logs", "eu-west-3").add_auth(r)
    assert "Credential=AKIAREAL/" in r.headers["Authorization"] and r.headers["X-Amz-Security-Token"] == "tok"


def test_repo_catalogs_mask_name_field_not_domain():
    from pathlib import Path
    e = server.load_engine(Path(__file__).parent / "catalogs")
    msg = ('[CustomerMetrics] hubspot_company={"id":"1","properties":{"cloud_instance":"https:\\/\\/sallywilliamson.matomo.cloud",'
           '"domain":"sallywilliamson.com","name":"Sally Williamson & Associates","website":"sallywilliamson.com"}}')
    out, _ = e.mask_text(json.dumps({"results": [[{"field": "@message", "value": msg}]]}), "json")
    value = json.loads(out)["results"][0][0]["value"]
    assert "Sally Williamson" not in value and '"name":"' in value
    assert value.count("sallywilliamson.com") == 2 and "sallywilliamson.matomo.cloud" in value


def test_ner_masks_free_text_names():
    msg = "Contact: Sally Williamson called about the Goals plugin"
    out = json.loads(server.mask_api(json.dumps({"results": [[{"field": "@message", "value": msg}]]})))
    value = out["results"][0][0]["value"]
    assert "Williamson" not in value and "Goals plugin" in value


def test_placeholder_mode():
    from pathlib import Path
    e = server.load_engine(Path("/nonexistent"), ner_model="", mode="placeholder")
    out, _ = e.mask_text('{"m": "login dave.ph@corp.example.org from 81.2.3.4"}', "json")
    assert json.loads(out)["m"] == "login __EMAIL_ADDRESS__ from __IP4_ADDRESS__"


def test_numbered_mode_round_trip(monkeypatch):
    from pathlib import Path
    monkeypatch.setattr(server, "_engine", server.load_engine(Path("/nonexistent"), ner_model="", mode="numbered"))
    out = json.loads(server.mask('{"m": "a.num@corp.example.org b.num@corp.example.org a.num@corp.example.org '
                                 'password=Correct-Horse-1"}', "json"))["m"]
    assert out == "__EMAIL_ADDRESS_1__ __EMAIL_ADDRESS_2__ __EMAIL_ADDRESS_1__ password=__CREDENTIAL__"
    assert json.loads(server.unmask('{"f": "__EMAIL_ADDRESS_2__ __CREDENTIAL__"}'))["f"] == "b.num@corp.example.org __CREDENTIAL__"


def test_fast_ner_skips_and_splits():
    calls = []

    class Fake:
        def find(self, texts):
            calls.extend(texts)
            return [[(t.index("Sally"), t.index("Sally") + 5)] if "Sally" in t else [] for t in texts]

    ner = server.FastNER(Fake())
    ner.NER_PIECE = 20
    long = "aaaa bbbb cccc dddd eeee Sally ffff"
    out = ner.find(["12345", '{"m": "Sally"}', "hi Sally", long])
    assert out[:3] == [[], [], [(3, 8)]]
    assert [long[s:e] for s, e in out[3]] == ["Sally"]
    assert "12345" not in calls and '{"m": "Sally"}' not in calls and all(len(c) <= 20 for c in calls)


def test_setup_script(tmp_path, monkeypatch):
    import subprocess
    for d in ("acme_123456789012", "beta_210987654321"):
        (tmp_path / d).mkdir()
        (tmp_path / d / "creds.json").write_text("{}")
    monkeypatch.setattr(server, "CREDS_DIR", tmp_path)
    home = tmp_path / "home"
    (home / ".aws").mkdir(parents=True)
    config, creds = home / ".aws" / "config", home / ".aws" / "credentials"
    config.write_text("[profile mine]\nregion = eu-west-1")  # no trailing newline

    def run(*args):  # new session: no /dev/tty, so the script runs non-interactively
        return subprocess.run(["sh", "-s", "--", *args], input=server.setup_script(), text=True, capture_output=True,
                              env={"HOME": str(home), "PATH": "/usr/bin:/bin"}, start_new_session=True)

    assert run().returncode == 0
    r = server.list_accounts()
    assert config.read_text() == "[profile mine]\nregion = eu-west-1\n" + r["aws_config"]
    assert creds.read_text() == r["aws_credentials"]
    assert run("2", "acme").returncode == 0  # reinstall by number and by name: replaced, not duplicated
    assert config.read_text().count("[profile acme]") == 1 and "[profile mine]" in config.read_text()
    assert creds.read_text().count("[beta]") == 1
    bad = run("nope")
    assert bad.returncode == 1 and "unknown account: nope" in bad.stderr
    (tmp_path / "it's_1").mkdir()
    (tmp_path / "it's_1" / "creds.json").write_text("{}")
    assert "it's" not in server.setup_script()


def test_unmasked_exceptions(tmp_path, monkeypatch):
    f = tmp_path / "donotmask.yaml"
    monkeypatch.setattr(server, "DONOTMASK_FILE", f)
    assert not server.unmasked("s3", "assets/x", "prod")  # no file: nothing exempt
    f.write_text("""
s3:
  - assets/**
  - {pattern: "logs/public/*.txt", accounts: [nonprod]}
log_groups:
  - /aws/lambda/hc-*
""")
    assert server.unmasked("s3", "assets/a/b/c.json", "prod")
    assert server.unmasked("s3", "logs/public/a.txt", "nonprod")
    assert not server.unmasked("s3", "logs/public/a.txt", "prod")  # other account
    assert not server.unmasked("s3", "logs/public/sub/a.txt", "nonprod")  # * stays in one segment
    assert not server.unmasked("s3", "assetsx/a", "prod")
    arn = '{"logGroupIdentifier": "arn:aws:logs:eu-west-3:123:log-group:/aws/lambda/hc-1:*"}'
    assert server.log_group(arn) == "/aws/lambda/hc-1"
    assert server.unmasked("log_groups", server.log_group('{"logGroupName": "/aws/lambda/hc-1"}'), "prod")
    assert not server.unmasked("log_groups", server.log_group('{"logGroupName": "/aws/lambda/app"}'), "prod")
    assert not server.unmasked("log_groups", server.log_group("{}"), "prod")
    assert server.list_notmasked("prod") == {"s3": ["assets/**"], "log_groups": ["/aws/lambda/hc-*"]}
    assert server.list_notmasked()["s3"] == ["assets/**", "logs/public/*.txt"]
    f.write_text("s3: [{pattern: assets/**, acounts: [prod]}]")  # typo: fail closed
    assert not server.unmasked("s3", "assets/a", "prod")
