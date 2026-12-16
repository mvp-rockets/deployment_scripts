"""The remote half's secrets: init_api.sh's check against secrets-manifest.json, then .env
written from the secret, and reload_secrets.sh (`secrets.sh <env> reload`). Each runs the real script in a
fake ~/apps layout with pm2, curl, npm and aws stubbed; node_modules comes from the real
nm_store through a stubbed `npm ci`."""
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
REMOTE = ROOT / "remote"

STUBS = {
    # pm2: record the call; jlist prints STUB_JLIST (default: none, like the default empty dump)
    "pm2": '#!/bin/sh\necho "pm2 $* (in $(pwd -P))" >> "$STUB_LOG"\n[ "$1" = jlist ] && echo "${STUB_JLIST:-[]}"\nexit 0\n',
    # curl: the health URL answers per STUB_HEALTH; webhook POSTs are recorded
    "curl": '#!/bin/bash\nfor a; do last=$a; done\nif [ "$last" = "$DORA_WEBHOOK_URL" ]; then echo "webhook $*" >> "$STUB_LOG"; exit 0; fi\n'
            '[ "$STUB_HEALTH" = ok ] && exit 0; exit 22\n',
    # npm: ci makes a node_modules; run <script> is recorded
    "npm": '#!/bin/bash\nif [ "$1" = ci ]; then mkdir -p node_modules/pkg && echo x > node_modules/pkg/index.js; exit 0; fi\n'
           'echo "npm $*" >> "$STUB_LOG"\n',
    # aws: the STUB_AWS_FAIL_AT'th call fails
    "aws": '#!/bin/sh\necho "aws $*" >> "$STUB_LOG"\n'
           '[ "$(grep -c ^aws "$STUB_LOG")" = "${STUB_AWS_FAIL_AT:-0}" ] && exit 1\ncat "$STUB_SECRET"\n',
    "node": "#!/bin/sh\necho v24.11.0\n",
}

MANIFEST = {"api": ["DB_HOST", "DB_PASSWORD"], "postiz": ["POSTIZ_KEY"]}  # ADR 0053's generated form


@pytest.fixture
def env(tmp_path):
    home = tmp_path / "home"
    svc = home / "apps" / "app" / "qa" / "api"
    (svc / "releases").mkdir(parents=True)
    for f in (REMOTE / "common").iterdir():
        shutil.copy(f, svc / f.name)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, body in STUBS.items():
        (bindir / name).write_text(body)
        (bindir / name).chmod(0o755)
    secret = tmp_path / "secret.json"
    secret.write_text(json.dumps({"DB_HOST": "h", "DB_PASSWORD": "p", "QUEUE_URL": "q"}))
    return {"home": home, "svc": svc, "bin": bindir, "log": tmp_path / "stub.log",
            "events": tmp_path / "events.jsonl", "secret": secret, "tmp": tmp_path}


TS_SCRIPTS = ["migration:run", "migration:seed"]   # init_api.sh with tsconfig.json
OLD_SCRIPTS = ["build:env", "db:migrate", "db:seed:all"]          # the older template


def make_release(env, sha, manifest=MANIFEST, health_url="http://127.0.0.1:4000/api/healthz",
                 scripts=TS_SCRIPTS, tsconfig=True, deploy_env=None):
    rel = env["svc"] / "releases" / sha
    rel.mkdir()
    for f in (REMOTE / "current").iterdir():
        shutil.copy(f, rel / f.name)
    (rel / "package.json").write_text(json.dumps({"name": "app", "scripts": {s: "true" for s in scripts}}))
    (rel / "package-lock.json").write_text('{"lockfileVersion": 3}')
    if tsconfig:
        (rel / "tsconfig.json").write_text("{}")
    (rel / "deploy.config.json").write_text('{"apps": []}')
    if manifest is not None:
        (rel / "secrets-manifest.json").write_text(json.dumps(manifest))
    lines = {"PROJECT_NAME": "app", "APP_ENV": "qa", "DEPLOY_SERVICE": "api", "GIT_COMMIT": sha,
             "GIT_BRANCH": "main", "DEPLOY_TRIGGER": "build-42", "ROOT_DEPLOYMENT_DIR": str(env["svc"].parent),
             "DEPLOYMENT_DIR": str(rel), "AWS_SM_SECRET_ID": "app-qa-api"}
    if health_url:
        lines["HEALTH_URL"] = health_url
    lines.update(deploy_env or {})
    (rel / ".env.deploy").write_text("".join(f"{k}={v}\n" for k, v in lines.items()))
    return rel


def run(env, cwd, script, dump="[]", **extra):  # dump: ~/.pm2/dump.pm2's content, None for no file
    e = {**os.environ, "HOME": str(env["home"]), "PATH": f"{env['bin']}:{os.environ['PATH']}",
         "STUB_LOG": str(env["log"]), "STUB_SECRET": str(env["secret"]), "STUB_HEALTH": "ok",
         "NAPSES_DEPLOY_EVENTS": str(env["events"]), "HEALTH_TIMEOUT": "2", "HEALTH_INTERVAL": "0.2", **extra}
    (env["home"] / ".pm2").mkdir(exist_ok=True)
    dump_file = env["home"] / ".pm2" / "dump.pm2"
    if dump is None:
        dump_file.unlink(missing_ok=True)
    else:
        dump_file.write_text(dump)
    return subprocess.run(["bash", script], cwd=cwd, capture_output=True, text=True, env=e, stdin=subprocess.DEVNULL)


def events(env):
    return [json.loads(ln) for ln in env["events"].read_text().splitlines()] if env["events"].exists() else []


def calls(env):
    return env["log"].read_text().splitlines() if env["log"].exists() else []


SECRET_ENV = "DB_HOST=h\nDB_PASSWORD=p\nQUEUE_URL=q\n"


# dotenv 16.4's parser (lib/main.js `parse`), ported: what the apps read .env with (@nestjs/config
# and dotenv). A value written to .env must come back from it unchanged.
DOTENV_LINE = re.compile(
    r"""(?:^|^)\s*(?:export\s+)?([\w.-]+)(?:\s*=\s*?|:\s+?)(\s*'(?:\\'|[^'])*'|\s*"(?:\\"|[^"])*"|\s*`(?:\\`|[^`])*`|[^#\r\n]+)?\s*(?:#.*)?(?:$|$)""",
    re.M)


def dotenv_parse(src):
    out = {}
    for m in DOTENV_LINE.finditer(re.sub(r"\r\n?", "\n", src)):
        value = (m.group(2) or "").strip()
        quote = value[:1]
        value = re.sub(r"""^(['"`])([\s\S]*)\1$""", r"\2", value, flags=re.M)
        if quote == '"':
            value = value.replace("\\n", "\n").replace("\\r", "\r")
        out[m.group(1)] = value
    return out


def test_the_ported_parser_reads_dotenv_s_own_examples():
    assert dotenv_parse("A=a # c\nB='b # x'\nC=\"l1\\nl2\"\nD=  d  \n") == \
        {"A": "a", "B": "b # x", "C": "l1\nl2", "D": "d"}


def test_init_api_uses_the_store_checks_secrets_then_writes_them_to_env(env):
    rel = make_release(env, "sha1")
    r = run(env, rel, "./init_api.sh")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (rel / "node_modules" / "pkg" / "index.js").exists() and (rel / ".nm-store-key").exists()
    assert "secrets manifest: ok (api)" in r.stdout
    assert [c.split()[1] for c in calls(env) if c.startswith(("aws", "npm"))][:3] == \
        ["secretsmanager", "run", "run"]   # the secret fetched once, for the check and the .env
    assert (rel / ".env").read_text() == SECRET_ENV
    assert (rel / ".env").stat().st_mode & 0o777 == 0o600
    assert not any("load-secrets" in c for c in calls(env))
    assert [e["event"] for e in events(env)] == ["deploy_start"]
    start = events(env)[0]
    assert (start["app"], start["env"], start["service"], start["sha"], start["branch"], start["trigger"]) == \
        ("app", "qa", "api", "sha1", "main", "build-42")


def test_env_keeps_values_as_the_secret_holds_them(env):
    env["secret"].write_text(json.dumps({"DB_URL": "postgres://u:p@h/db?a=b", "PORT": 8000, "ON": True}))
    rel = make_release(env, "sha1", manifest=None)
    r = run(env, rel, "./init_api.sh")
    assert r.returncode == 0, r.stderr
    assert (rel / ".env").read_text() == "DB_URL=postgres://u:p@h/db?a=b\nPORT=8000\nON=true\n"


TRICKY = {
    "PEM": "-----BEGIN KEY-----\nMIIB\n-----END KEY-----",
    "HASH": "pa ss#word", "SPACES": "  padded  ", "QUOTE1": "it's", "QUOTE2": 'say "hi"',
    "DOLLAR": "a$b", "BACKTICK": "a`b", "ESCAPES": "C:\\new\\road", "EMPTY": "", "BOTH_QUOTES": "it's \"x\"", "Q_AND_BS_N": "a'b\\nc",
    "JSON": {"a": [1, "x y"]}, "URL": "postgres://u:p@h/db?a=b", "PORT": 8000, "ON": True,
}


def test_env_values_come_back_unchanged_through_dotenv(env):
    env["secret"].write_text(json.dumps(TRICKY))
    rel = make_release(env, "sha1", manifest=None)
    r = run(env, rel, "./init_api.sh")
    assert r.returncode == 0, r.stderr
    want = {k: v if isinstance(v, str) else json.dumps(v, separators=(",", ":")) if isinstance(v, dict)
            else str(v).lower() if isinstance(v, bool) else str(v) for k, v in TRICKY.items()}
    assert dotenv_parse((rel / ".env").read_text()) == want


@pytest.mark.parametrize("secret, named", [
    ({"ALL3_BS_N": "a'b`c\"d\\ne"}, "ALL3_BS_N"),   # only double quotes left, which turn \n into a newline
    ({"ALL3": "a'b\"c`d"}, "ALL3"),                    # every quote kind: none of dotenv's forms holds it
    ({"TRAILING_BS": "ends with\\"}, "TRAILING_BS"),  # a closing quote after it reads as escaped
    ({"CR": "line1\rline2"}, "CR"),                  # dotenv turns \r and \r\n into \n first
    ({"BAD KEY": "bad-key-value"}, "BAD KEY"),        # a name dotenv can't read
])
def test_a_value_dotenv_cannot_hold_fails_the_deploy_naming_only_the_key(env, secret, named):
    env["secret"].write_text(json.dumps({**secret, "OK": "fine"}))
    rel = make_release(env, "sha1", manifest=None)
    r = run(env, rel, "./init_api.sh")
    assert r.returncode != 0 and named in r.stderr, r.stderr
    for v in secret.values():
        assert v not in r.stdout + r.stderr
    assert not (rel / ".env").exists() and [f.name for f in rel.glob(".env.*")] == [".env.deploy"]


def test_a_secret_that_is_not_an_object_fails_the_deploy(env):
    env["secret"].write_text('"just a string"')
    rel = make_release(env, "sha1", manifest=None)
    r = run(env, rel, "./init_api.sh")
    assert r.returncode != 0 and "the secret is not a JSON object" in r.stderr
    assert not (rel / ".env").exists()
    assert [f.name for f in rel.glob(".env.*")] == [".env.deploy"]  # no temp file left
    assert not any(c.startswith("npm run migration") for c in calls(env))


def test_missing_required_secret_fails_before_env_is_written(env):
    env["secret"].write_text(json.dumps({"DB_HOST": "h"}))
    rel = make_release(env, "sha1")
    r = run(env, rel, "./init_api.sh")
    assert r.returncode != 0
    assert "keys missing from the secret for api: DB_PASSWORD" in r.stderr
    assert not (rel / ".env").exists()
    end = events(env)[-1]
    assert (end["event"], end["result"], end["stage"]) == ("deploy_end", "failure", "init")
    assert isinstance(end["duration_s"], int)


def test_unlisted_secret_keys_only_warn(env):
    env["secret"].write_text(json.dumps({"DB_HOST": "h", "DB_PASSWORD": "p", "OLD_AWS_KEY": "k"}))
    for sha in ("sha1", "sha2"):
        r = run(env, make_release(env, sha), "./init_api.sh")
        assert r.returncode == 0, r.stderr
        assert "WARNING: keys in the secret that api's list doesn't name: OLD_AWS_KEY" in r.stderr


def test_a_service_without_a_list_is_not_checked(env):
    r = run(env, make_release(env, "sha1", manifest={"postiz": ["POSTIZ_KEY"]}), "./init_api.sh")
    assert r.returncode == 0 and "no key list for 'api'" in r.stderr
    assert (env["svc"] / "releases" / "sha1" / ".env").read_text() == SECRET_ENV


def test_adr_0020_manifest_is_read_as_its_required_keys(env):
    old = {"services": {"api": {"required": ["DB_HOST", "MISSING_ONE"], "optional": ["SENTRY_DSN"]}}}
    r = run(env, make_release(env, "sha1", manifest=old), "./init_api.sh")
    assert r.returncode != 0 and "for api: MISSING_ONE" in r.stderr and "SENTRY_DSN" not in r.stderr


def test_no_manifest_warns_and_continues(env):
    rel = make_release(env, "sha1", manifest=None)
    r = run(env, rel, "./init_api.sh")
    assert r.returncode == 0 and "secrets manifest: none at" in r.stderr
    assert len([c for c in calls(env) if c.startswith("aws")]) == 1
    assert (rel / ".env").read_text() == SECRET_ENV


# --- reload_secrets.sh: `secrets.sh <env> reload` in the live release (ADR 0053) ---

def live_release(env, health="ok"):
    rel = make_release(env, "sha1")
    (env["svc"] / "current").symlink_to(rel)
    (rel / ".env").write_text("DB_PASSWORD=old\n")
    return rel


def reload(env, **extra):
    return run(env, env["svc"] / "current", "./reload_secrets.sh", **extra)


def test_reload_checks_loads_reloads_and_passes_the_health_gate(env):
    rel = live_release(env)
    r = reload(env)
    assert r.returncode == 0, r.stdout + r.stderr
    assert (rel / ".env").read_text() == SECRET_ENV
    seq = [c for c in calls(env) if c.startswith(("aws", "npm", "pm2"))]
    assert [c.split()[0] for c in seq] == ["aws", "pm2"] and "startOrReload deploy.config.json" in seq[1]
    end = events(env)[-1]
    assert (end["event"], end["outcome"], end["health"]) == ("secrets_reload", "success", "pass")
    assert "result" not in end  # not counted as a deploy


def test_reload_with_a_missing_key_changes_nothing(env):
    rel = live_release(env)
    env["secret"].write_text(json.dumps({"DB_HOST": "h"}))
    r = reload(env)
    assert r.returncode != 0 and "for api: DB_PASSWORD" in r.stderr
    assert not any(c.startswith(("npm", "pm2")) for c in calls(env))
    assert (rel / ".env").read_text() == "DB_PASSWORD=old\n"
    assert (events(env)[-1]["outcome"], events(env)[-1]["stage"]) == ("failure", "check")


@pytest.mark.parametrize("stage, extra, secret", [
    ("health", {"STUB_HEALTH": "down"}, None),
    ("load", {}, {"DB_HOST": "h", "DB_PASSWORD": "ends with\\"}),   # passes the check, can't be written
])
def test_reload_failure_restores_the_previous_values(env, stage, extra, secret):
    rel = live_release(env)
    if secret:
        env["secret"].write_text(json.dumps(secret))
    r = reload(env, **extra)
    assert r.returncode != 0
    assert (rel / ".env").read_text() == "DB_PASSWORD=old\n"
    assert any(c.startswith("pm2 startOrReload") for c in calls(env))
    end = events(env)[-1]
    assert (end["event"], end["outcome"], end["stage"], end["restored"]) == ("secrets_reload", "failure", stage, "true")
