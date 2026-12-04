#!/usr/bin/env python3
"""Mirror GitHub (org/user) -> GitLab (group). Branches and tags only.

Each cycle:
  1. Lists repos from the organization on GitHub (including private ones).
  2. Lists projects in the GitLab group and creates missing ones.
  3. Enqueues each repo in a pool of WORKERS threads:
     fetch to local bare clone -> push to GitLab.
"""
import base64
import fnmatch
import fcntl
import json
import logging
import os
import re
import signal
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
def env(name, default=None, required=False):
    value = os.environ.get(name, default)
    if required and not value:
        sys.exit(f"ERROR: missing environment variable {name}")
    return value


def env_bool(name, default="true"):
    return env(name, default).strip().lower() in ("1", "true", "yes", "y", "on")


# GitHub (source)
GITHUB_URL = env("GITHUB_URL", "https://github.com").rstrip("/")
GITHUB_ORG = env("GITHUB_ORG", required=True)
GITHUB_TOKEN = env("GITHUB_TOKEN", required=True)
_default_api = (
    "https://api.github.com" if GITHUB_URL == "https://github.com" else f"{GITHUB_URL}/api/v3"
)
GITHUB_API = env("GITHUB_API", _default_api).rstrip("/")

# GitLab (destination)
GITLAB_URL = env("GITLAB_URL", required=True).rstrip("/")
GITLAB_TOKEN = env("GITLAB_TOKEN", required=True)
GITLAB_GROUP = env("GITLAB_GROUP") or GITHUB_ORG
GITLAB_VERIFY_SSL = env_bool("GITLAB_VERIFY_SSL", "true")

INTERVAL = int(env("SYNC_INTERVAL_SECONDS", "600"))
WORKERS = max(1, int(env("WORKERS", "4")))
INCLUDE_ARCHIVED = env_bool("INCLUDE_ARCHIVED", "true")


def patterns(name, default=""):
    """Comma-separated glob patterns, lowercased for case-insensitive matching."""
    return [x.strip().lower() for x in (env(name) or default).split(",") if x.strip()]


INCLUDE = patterns("INCLUDE_REPOS", "*")
EXCLUDE = patterns("EXCLUDE_REPOS")
GIT_TIMEOUT = int(env("GIT_TIMEOUT_SECONDS", "1800"))
RETRIES = max(0, int(env("RETRIES", "2")))

DATA_DIR = Path(env("DATA_DIR", "/data"))
REPOS_DIR = DATA_DIR / "repos"

STOP = threading.Event()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s [%(threadName)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("mirror")


# --------------------------------------------------------------------------- #
# Utilities
# --------------------------------------------------------------------------- #
def scrub(text):
    """Masks tokens in any text that goes to logs."""
    for secret in (GITHUB_TOKEN, GITLAB_TOKEN):
        if secret:
            text = text.replace(secret, "***")
            text = text.replace(base64.b64encode(f"x-access-token:{secret}".encode()).decode(), "***")
            text = text.replace(base64.b64encode(f"oauth2:{secret}".encode()).decode(), "***")
    return text


def basic_header(user, token):
    return "Authorization: Basic " + base64.b64encode(f"{user}:{token}".encode()).decode()


def gl_path(name):
    """Converts a GitHub repo name into a valid GitLab path."""
    p = re.sub(r"[^A-Za-z0-9_.-]", "-", name)
    p = re.sub(r"^[^A-Za-z0-9_]+", "", p)
    while True:
        new = re.sub(r"(\.git|\.atom)$", "", p).rstrip(".-")
        if new == p:
            break
        p = new
    return p or "repo"


class ApiError(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body}")
        self.status = status
        self.body = body


class GitError(Exception):
    pass


# --------------------------------------------------------------------------- #
# HTTP Clients (GitHub / GitLab)
# --------------------------------------------------------------------------- #
class Api:
    def __init__(self, base, headers, verify=True):
        self.base = base
        self.headers = {"Content-Type": "application/json", **headers}
        self.ctx = None if verify else ssl._create_unverified_context()

    def request(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers=self.headers)
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=60, context=self.ctx) as resp:
                    raw = resp.read()
                    return json.loads(raw) if raw else None
            except urllib.error.HTTPError as e:
                if e.code in (502, 503, 504) and attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                raise ApiError(e.code, scrub(e.read().decode(errors="replace")[:500])) from None
            except urllib.error.URLError:
                if attempt < 2:
                    time.sleep(2 ** attempt)
                    continue
                raise


github = Api(
    GITHUB_API,
    {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "gitlab-mirror",
    },
)
gitlab = Api(f"{GITLAB_URL}/api/v4", {"PRIVATE-TOKEN": GITLAB_TOKEN}, verify=GITLAB_VERIFY_SSL)


# --------------------------------------------------------------------------- #
# Git
# --------------------------------------------------------------------------- #
GIT_ENV = {
    **os.environ,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_CONFIG_COUNT": "4",
    "GIT_CONFIG_KEY_0": f"http.{GITHUB_URL}/.extraHeader",
    "GIT_CONFIG_VALUE_0": basic_header("x-access-token", GITHUB_TOKEN),
    "GIT_CONFIG_KEY_1": f"http.{GITLAB_URL}/.extraHeader",
    "GIT_CONFIG_VALUE_1": basic_header("oauth2", GITLAB_TOKEN),
    "GIT_CONFIG_KEY_2": f"http.{GITLAB_URL}/.sslVerify",
    "GIT_CONFIG_VALUE_2": "true" if GITLAB_VERIFY_SSL else "false",
    "GIT_CONFIG_KEY_3": "http.postBuffer",
    "GIT_CONFIG_VALUE_3": "524288000",
}


def git(args, cwd=None, check=True):
    try:
        p = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=GIT_ENV,
            capture_output=True,
            text=True,
            timeout=GIT_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise GitError(f"timeout ({GIT_TIMEOUT}s) in: git {args[0]}") from None
    if check and p.returncode != 0:
        raise GitError(scrub(f"git {args[0]} failed: {p.stderr.strip()[-800:]}"))
    return p


def ensure_mirror(mirror: Path, name: str):
    """Creates the local bare clone (heads and tags only) if it doesn't exist."""
    if (mirror / "HEAD").exists():
        return
    mirror.mkdir(parents=True, exist_ok=True)
    git(["init", "--bare", "--quiet"], cwd=mirror)
    git(["remote", "add", "origin", f"{GITHUB_URL}/{GITHUB_ORG}/{name}.git"], cwd=mirror)
    git(["config", "remote.origin.fetch", "+refs/heads/*:refs/heads/*"], cwd=mirror)
    git(["config", "--add", "remote.origin.fetch", "+refs/tags/*:refs/tags/*"], cwd=mirror)
    git(["config", "gc.auto", "0"], cwd=mirror)


def has_refs(mirror: Path):
    p = git(["for-each-ref", "--count=1", "refs/heads", "refs/tags"], cwd=mirror)
    return bool(p.stdout.strip())


# --------------------------------------------------------------------------- #
# GitLab: group, projects, branch protection
# --------------------------------------------------------------------------- #
@dataclass
class Ctx:
    group_id: int
    projects: dict
    fresh: set = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)


def list_github_repos():
    repos, page = [], 1
    while True:
        data = github.request("GET", f"/orgs/{GITHUB_ORG}/repos?type=all&per_page=100&page={page}")
        repos.extend(data)
        if len(data) < 100:
            break
        page += 1
    out, unused = [], set(INCLUDE + EXCLUDE)
    for r in repos:
        name = r["name"].lower()
        inc = [p for p in INCLUDE if fnmatch.fnmatchcase(name, p)]
        exc = [p for p in EXCLUDE if fnmatch.fnmatchcase(name, p)]
        unused.difference_update(inc + exc)
        if not inc or exc:
            continue
        if r.get("archived") and not INCLUDE_ARCHIVED:
            continue
        out.append(r)
    for p in sorted(unused):
        log.warning("Pattern %r in INCLUDE_REPOS/EXCLUDE_REPOS matches no GitHub repo", p)
    if len(out) != len(repos):
        log.info("Filters: %d of %d GitHub repos selected", len(out), len(repos))
    return out


def load_gitlab_group():
    group = gitlab.request("GET", f"/groups/{urllib.parse.quote(GITLAB_GROUP, safe='')}")
    gid = group["id"]
    projects, page = {}, 1
    while True:
        data = gitlab.request(
            "GET", f"/groups/{gid}/projects?per_page=100&page={page}&include_subgroups=false&simple=true"
        )
        for p in data:
            projects[p["path"]] = p
        if len(data) < 100:
            break
        page += 1
    return gid, projects


def get_or_create_project(repo, path, ctx: Ctx):
    with ctx.lock:
        project = ctx.projects.get(path)
        if project:
            return project
        name = repo["name"] if repo["name"] == path else path
        project = gitlab.request(
            "POST",
            "/projects",
            {
                "name": name,
                "path": path,
                "namespace_id": ctx.group_id,
                "visibility": "private",
                "description": (repo.get("description") or "")[:2000],
                "initialize_with_readme": False,
            },
        )
        ctx.projects[path] = project
        ctx.fresh.add(path)
        log.info("Project created in GitLab: %s/%s", GITLAB_GROUP, path)
        return project


def ensure_force_push(project_id):
    """Allows force-push on protected branches. Returns True if something changed."""
    changed = False
    branches = gitlab.request("GET", f"/projects/{project_id}/protected_branches?per_page=100") or []
    for pb in branches:
        if not pb.get("allow_force_push"):
            gitlab.request(
                "PATCH",
                f"/projects/{project_id}/protected_branches/{urllib.parse.quote(pb['name'], safe='')}",
                {"allow_force_push": True},
            )
            changed = True
    return changed


def push(mirror: Path, path: str, project: dict):
    url = f"{GITLAB_URL}/{GITLAB_GROUP}/{path}.git"
    cmd = ["push", "--prune", url, "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"]
    p = git(cmd, cwd=mirror, check=False)
    if p.returncode == 0:
        return
    # Likely protected branch: enable force-push and retry once
    if ensure_force_push(project["id"]):
        p = git(cmd, cwd=mirror, check=False)
        if p.returncode == 0:
            return
    raise GitError(scrub(f"git push failed: {p.stderr.strip()[-800:]}"))


# --------------------------------------------------------------------------- #
# Per-repo synchronization
# --------------------------------------------------------------------------- #
def sync_repo(repo, ctx: Ctx):
    name = repo["name"]
    path = gl_path(name)
    default_branch = repo.get("default_branch") or "main"

    project = get_or_create_project(repo, path, ctx)
    mirror = REPOS_DIR / f"{name}.git"

    ensure_mirror(mirror, name)
    git(["fetch", "--prune", "origin"], cwd=mirror)

    if not has_refs(mirror):
        return "empty"

    ref = f"refs/heads/{default_branch}"
    if git(["show-ref", "--verify", "--quiet", ref], cwd=mirror, check=False).returncode == 0:
        git(["symbolic-ref", "HEAD", ref], cwd=mirror)

    push(mirror, path, project)

    with ctx.lock:
        was_fresh = path in ctx.fresh
    if was_fresh:
        try:
            gitlab.request("PUT", f"/projects/{project['id']}", {"default_branch": default_branch})
        except ApiError as e:
            log.warning("%s: could not set default_branch (%s)", name, e)
        ensure_force_push(project["id"])
        with ctx.lock:
            ctx.fresh.discard(path)
        return "created"
    return "ok"


def sync_with_retries(repo, ctx: Ctx):
    name = repo["name"]
    last = None
    for attempt in range(1, RETRIES + 2):
        if STOP.is_set():
            return name, "skipped", None
        try:
            t0 = time.monotonic()
            status = sync_repo(repo, ctx)
            log.info("%-40s %s (%.1fs)", name, status, time.monotonic() - t0)
            return name, status, None
        except Exception as e:  # noqa: BLE001
            last = scrub(str(e))
            log.warning("%s: attempt %d/%d failed: %s", name, attempt, RETRIES + 1, last)
            if attempt <= RETRIES:
                STOP.wait(min(5 * attempt, 30))
    return name, "error", last


# --------------------------------------------------------------------------- #
# Cycle
# --------------------------------------------------------------------------- #
def write_status(data):
    tmp = DATA_DIR / "status.json.tmp"
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(DATA_DIR / "status.json")


def run_cycle():
    started = time.time()
    repos = list_github_repos()
    group_id, projects = load_gitlab_group()
    new = [r["name"] for r in repos if gl_path(r["name"]) not in projects]
    log.info("Cycle: %d repos on GitHub, %d projects in GitLab, %d new. Workers=%d",
             len(repos), len(projects), len(new), WORKERS)

    ctx = Ctx(group_id=group_id, projects=projects)
    results = {"ok": 0, "created": 0, "empty": 0, "skipped": 0}
    errors = {}

    with ThreadPoolExecutor(max_workers=WORKERS, thread_name_prefix="w") as pool:
        futures = [pool.submit(sync_with_retries, r, ctx) for r in repos]
        for fut in as_completed(futures):
            name, status, err = fut.result()
            if status == "error":
                errors[name] = err
            else:
                results[status] += 1

    duration = time.time() - started
    log.info("End of cycle in %.0fs: %s, errors=%d", duration, results, len(errors))
    for n, e in errors.items():
        log.error("  ERROR %s: %s", n, e)
    if duration > INTERVAL:
        log.warning("The cycle took longer than the interval (%ds). Consider increasing WORKERS.", INTERVAL)

    write_status({
        "started": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(started)),
        "duration_seconds": round(duration, 1),
        "total": len(repos),
        "results": results,
        "errors": errors,
    })


def main():
    REPOS_DIR.mkdir(parents=True, exist_ok=True)

    lock_file = open(DATA_DIR / ".lock", "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("ERROR: another instance is already using this DATA_DIR")

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: STOP.set())

    log.info("Starting mirror %s/%s -> %s/%s every %ds",
             GITHUB_URL, GITHUB_ORG, GITLAB_URL, GITLAB_GROUP, INTERVAL)
    while not STOP.is_set():
        t0 = time.monotonic()
        try:
            run_cycle()
        except Exception:  # noqa: BLE001
            log.exception("General cycle failure")
        STOP.wait(max(0, INTERVAL - (time.monotonic() - t0)))
    log.info("Stopped.")


if __name__ == "__main__":
    main()