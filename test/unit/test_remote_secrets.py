"""The remote half's secrets: init_api.sh and reload_secrets.sh (`secrets.sh <env> reload`) call
the host's napses-secret-env (remote/common/secret_env.sh) for the check and the .env, after its
contract version. Each runs the real script in a fake ~/apps layout with pm2, curl, npm, aws and
the tool stubbed; node_modules comes from the real nm_store through a stubbed `npm ci`. The
tool's own behaviour (the fetch, the manifest check, the dotenv round trip) is tested where it
lives, in the server template (tests/unit/test_napses_secret_env.py)."""
import json
import os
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
    # aws: recorded and failing: the kit itself makes no AWS call, the host's tool does
    "aws": '#!/bin/sh\necho "aws $*" >> "$STUB_LOG"\nexit 1\n',
    # the host's tool: --version prints STUB_TOOL_VERSION (1); else records its argv and exits
    # STUB_TOOL_RC (0), writing STUB_TOOL_ENV to --out's file on success
    "napses-secret-env": '#!/bin/bash\n[ "$1" = --version ] && { echo "${STUB_TOOL_VERSION:-1}"; exit 0; }\n'
                         'echo "napses-secret-env $*" >> "$STUB_LOG"\nrc=${STUB_TOOL_RC:-0}\n'
                         'while [ $# -gt 0 ]; do [ "$1" = --out ] && out=$2; shift; done\n'
                         '[ "$rc" = 0 ] && [ -n "$out" ] && (umask 077; printf "%s" "$STUB_TOOL_ENV" > "$out")\n'
                         'exit "$rc"\n',
    "node": "#!/bin/sh\necho v24.11.0\n",
}

SECRET_ENV = "DB_HOST=h\nDB_PASSWORD=p\n"   # what the stubbed tool writes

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
    return {"home": home, "svc": svc, "bin": bindir, "log": tmp_path / "stub.log",
            "events": tmp_path / "events.jsonl", "tmp": tmp_path}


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
         "STUB_LOG": str(env["log"]), "STUB_TOOL_ENV": SECRET_ENV, "STUB_HEALTH": "ok",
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


def tool_calls(env):
    return [c.split()[1:] for c in calls(env) if c.startswith("napses-secret-env")]


def test_init_api_has_the_host_tool_check_and_write_env(env):
    rel = make_release(env, "sha1")
    r = run(env, rel, "./init_api.sh")
    assert r.returncode == 0, r.stdout + r.stderr
    assert (rel / "node_modules" / "pkg" / "index.js").exists() and (rel / ".nm-store-key").exists()
    assert tool_calls(env) == [["--secret-id", "app-qa-api", "--manifest", f"{rel}/secrets-manifest.json",
                                "--service", "api", "--out", f"{rel}/.env"]]
    assert [c.split()[0] for c in calls(env)][:3] == ["napses-secret-env", "npm", "npm"]  # before the migrations
    assert (rel / ".env").read_text() == SECRET_ENV
    assert not any(c.startswith("aws") or "load-secrets" in c for c in calls(env))
    assert [e["event"] for e in events(env)] == ["deploy_start"]
    start = events(env)[0]
    assert (start["app"], start["env"], start["service"], start["sha"], start["branch"], start["trigger"]) == \
        ("app", "qa", "api", "sha1", "main", "build-42")


def test_init_api_passes_secrets_manifest(env):
    rel = make_release(env, "sha1", deploy_env={"SECRETS_MANIFEST": "/elsewhere/m.json"})
    run(env, rel, "./init_api.sh")
    assert tool_calls(env)[0][2:6] == ["--manifest", "/elsewhere/m.json", "--service", "api"]


@pytest.mark.parametrize("version, named", [(None, "is not on this host"), ("2", "has contract 2")])
def test_init_api_preflight_refuses_a_host_without_the_tool_s_contract(env, version, named):
    rel = make_release(env, "sha1")
    if version is None:
        (env["bin"] / "napses-secret-env").unlink()
    r = run(env, rel, "./init_api.sh", **({"STUB_TOOL_VERSION": version} if version else {}))
    assert r.returncode != 0 and named in r.stderr and "this kit needs contract 1" in r.stderr, r.stderr
    assert not (rel / "node_modules").exists() and not tool_calls(env)
    assert not any(c.startswith("npm") for c in calls(env))
    end = events(env)[-1]
    assert (end["event"], end["result"], end["stage"]) == ("deploy_end", "failure", "preflight")


def test_the_older_template_needs_no_tool(env):
    (env["bin"] / "napses-secret-env").unlink()
    rel = make_release(env, "sha1", scripts=OLD_SCRIPTS, tsconfig=False)
    r = run(env, rel, "./init_api.sh")
    assert r.returncode == 0, r.stderr
    assert [c for c in calls(env) if c.startswith("npm")][0] == "npm run build:env"


@pytest.mark.parametrize("rc", [2, 1])
def test_a_tool_failure_fails_the_deploy_before_the_migrations(env, rc):
    rel = make_release(env, "sha1")
    r = run(env, rel, "./init_api.sh", STUB_TOOL_RC=str(rc))
    assert r.returncode != 0
    assert not (rel / ".env").exists() and not any(c.startswith("npm run migration") for c in calls(env))
    end = events(env)[-1]
    assert (end["event"], end["result"], end["stage"]) == ("deploy_end", "failure", "init")


def test_no_secret_id_fails_naming_it(env):
    rel = make_release(env, "sha1", deploy_env={"AWS_SM_SECRET_ID": ""})
    r = run(env, rel, "./init_api.sh")
    assert r.returncode != 0 and "AWS_SM_SECRET_ID is not set" in r.stderr and not tool_calls(env)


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
    assert tool_calls(env) == [["--secret-id", "app-qa-api", "--manifest", f"{rel}/secrets-manifest.json",
                                "--service", "api", "--out", ".env"]]
    seq = [c for c in calls(env) if c.startswith(("aws", "npm", "pm2", "napses-secret-env"))]
    assert [c.split()[0] for c in seq] == ["napses-secret-env", "pm2"] and "startOrReload deploy.config.json" in seq[1]
    end = events(env)[-1]
    assert (end["event"], end["outcome"], end["health"]) == ("secrets_reload", "success", "pass")
    assert "result" not in end  # not counted as a deploy


@pytest.mark.parametrize("stage, extra, drop_tool", [
    ("check", {"STUB_TOOL_RC": "2"}, False),          # the fetch or the manifest check failed
    ("preflight", {"STUB_TOOL_VERSION": "2"}, False),  # another contract
    ("preflight", {}, True),                           # no tool on the host
])
def test_reload_that_fails_its_check_or_preflight_changes_nothing(env, stage, extra, drop_tool):
    rel = live_release(env)
    if drop_tool:
        (env["bin"] / "napses-secret-env").unlink()
    r = reload(env, **extra)
    assert r.returncode != 0 and "reload: nothing changed" in r.stderr
    assert not any(c.startswith(("npm", "pm2")) for c in calls(env))
    assert (rel / ".env").read_text() == "DB_PASSWORD=old\n"
    assert (events(env)[-1]["outcome"], events(env)[-1]["stage"]) == ("failure", stage)


def test_reload_on_the_older_template_only_checks_then_builds_env(env):
    rel = make_release(env, "sha1", scripts=OLD_SCRIPTS, tsconfig=False)
    (env["svc"] / "current").symlink_to(rel)
    r = reload(env)
    assert r.returncode == 0, r.stderr
    assert tool_calls(env) == [["--secret-id", "app-qa-api", "--manifest", f"{rel}/secrets-manifest.json",
                                "--service", "api"]]
    assert [c.split()[:3] for c in calls(env) if c.startswith(("npm", "pm2"))][:1] == [["npm", "run", "build:env"]]


@pytest.mark.parametrize("stage, extra", [
    ("health", {"STUB_HEALTH": "down"}),
    ("load", {"STUB_TOOL_RC": "1"}),   # passed the check, the write failed
])
def test_reload_failure_restores_the_previous_values(env, stage, extra):
    rel = live_release(env)
    r = reload(env, **extra)
    assert r.returncode != 0
    assert (rel / ".env").read_text() == "DB_PASSWORD=old\n"
    assert any(c.startswith("pm2 startOrReload") for c in calls(env))
    end = events(env)[-1]
    assert (end["event"], end["outcome"], end["stage"], end["restored"]) == ("secrets_reload", "failure", stage, "true")
