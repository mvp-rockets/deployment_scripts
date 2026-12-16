"""remote/common/release_prune.sh (hanging releases: releases/<sha> directories
deployment_history doesn't list, left by failed deploys) and its use in
clean_up_old_deployment.sh. Runs the real scripts on a fake ~/apps layout."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
COMMON = ROOT / "remote" / "common"
PRUNE = COMMON / "release_prune.sh"


def service(home, app="app", env="qa", name="api", releases=(), history=None, current=None):
    svc = home / "apps" / app / env / name
    (svc / "releases").mkdir(parents=True)
    for sha in releases:
        (svc / "releases" / sha).mkdir()
        (svc / "releases" / sha / "index.js").write_text("x" * 4096)
    if history is not None:
        (svc / "deployment_history").write_text("".join(f"{s}\n" for s in history))
    if current:
        (svc / "current").symlink_to(svc / "releases" / current)
    return svc


def prune(home, *args, age="0", cwd=None):
    e = {**os.environ, "HOME": str(home), "RELEASE_PRUNE_MIN_AGE_MIN": age}
    if age is None:
        e.pop("RELEASE_PRUNE_MIN_AGE_MIN")
    return subprocess.run(["bash", str(PRUNE), *map(str, args)], cwd=cwd or home, capture_output=True,
                          text=True, env=e, stdin=subprocess.DEVNULL)


def names(svc):
    return sorted(p.name for p in (svc / "releases").iterdir())


@pytest.fixture
def home(tmp_path):
    return tmp_path / "home"


def test_removes_unlisted_releases_and_keeps_listed_and_current(home):
    svc = service(home, releases=["a", "b", "c", "failed1", "failed2"], history=["b", "c"], current="c")
    (svc / "current").unlink()
    (svc / "current").symlink_to(svc / "releases" / "a")   # rolled back by hand: current not in history
    r = prune(home, svc)
    assert r.returncode == 0, r.stderr
    assert names(svc) == ["a", "b", "c"]
    assert "removed 2 release(s)" in r.stdout


def test_keeps_the_release_the_env_level_current_points_at(home):
    # deon and track_app link <app>/<env>/current, not <service>/current; a stopped app
    # whose last deploy failed after start_service.sh has its live release unlisted
    svc = service(home, releases=["b", "live", "failed1"], history=["b"])
    (svc.parent / "current").symlink_to(svc / "releases" / "live")
    r = prune(home, svc)
    assert r.returncode == 0, r.stderr
    assert names(svc) == ["b", "live"]


def test_dry_run_lists_and_removes_nothing(home):
    svc = service(home, releases=["b", "failed1"], history=["b"], current="b")
    r = prune(home, "--dry-run", svc)
    assert r.returncode == 0, r.stderr
    assert names(svc) == ["b", "failed1"]
    assert f"would remove {svc}/releases/failed1" in r.stdout
    assert "would remove 1 release(s)" in r.stdout


def test_a_recent_release_is_kept_as_a_deploy_in_progress(home):
    svc = service(home, releases=["b", "inflight"], history=["b"], current="b")
    r = prune(home, svc, age=None)   # default 120 minutes
    assert r.returncode == 0, r.stderr
    assert names(svc) == ["b", "inflight"]
    assert "keep" in r.stdout and "inflight" in r.stdout


def test_a_service_without_history_is_skipped(home):
    svc = service(home, releases=["x", "y"], history=None, current="y")
    r = prune(home, svc)
    assert r.returncode == 0, r.stderr
    assert names(svc) == ["x", "y"]
    assert "no deployment_history" in r.stdout


def test_a_release_a_process_runs_in_is_kept(home):
    svc = service(home, releases=["b", "orphan"], history=["b"], current="b")
    (svc / "releases" / "orphan" / "lib").mkdir()
    proc = subprocess.Popen(["sleep", "30"], cwd=svc / "releases" / "orphan" / "lib")
    try:
        r = prune(home, svc)
    finally:
        proc.kill()
        proc.wait()
    assert r.returncode == 0, r.stderr
    assert names(svc) == ["b", "orphan"]
    assert "a process runs in it" in r.stdout


def test_all_sweeps_every_service_and_skips_the_store(home):
    api = service(home, releases=["b", "f1"], history=["b"], current="b")
    web = service(home, name="web", releases=["w", "f2"], history=["w"], current="w")
    other = service(home, app="other", env="uat", releases=["o", "f3"], history=["o"], current="o")
    store = home / "apps" / ".nm-store" / "app" / "releases"   # never a service, whatever its name
    (store / "keep").mkdir(parents=True)
    r = prune(home, "--all")
    assert r.returncode == 0, r.stderr
    assert (names(api), names(web), names(other)) == (["b"], ["w"], ["o"])
    assert (store / "keep").is_dir()
    assert "removed 3 release(s)" in r.stdout


def test_usage_error_without_a_target(home):
    home.mkdir(parents=True)
    assert prune(home).returncode == 2


def cleanup(svc, home):
    for f in ("clean_up_old_deployment.sh", "release_prune.sh", "nm_store.sh"):
        shutil.copy(COMMON / f, svc / f)
    e = {**os.environ, "HOME": str(home), "RELEASE_PRUNE_MIN_AGE_MIN": "0", "NM_GC_MIN_AGE_MIN": "0"}
    return subprocess.run(["bash", "./clean_up_old_deployment.sh"], cwd=svc, capture_output=True, text=True,
                          env=e, stdin=subprocess.DEVNULL)


def test_cleanup_removes_hanging_releases_too(home):
    svc = service(home, releases=["s1", "s2", "s3", "failed"], history=["s1", "s2", "s3"], current="s3")
    r = cleanup(svc, home)
    assert r.returncode == 0, r.stderr
    assert names(svc) == ["s2", "s3"]
    assert (svc / "deployment_history").read_text() == "s2\ns3\n"


def test_cleanup_keeps_a_redeployed_sha_still_in_history(home):
    # A, B, then A again: dropping the oldest line must not delete the live release
    svc = service(home, releases=["A", "B"], history=["A", "B", "A"], current="A")
    r = cleanup(svc, home)
    assert r.returncode == 0, r.stderr
    assert names(svc) == ["A", "B"]
    assert (svc / "deployment_history").read_text() == "B\nA\n"
