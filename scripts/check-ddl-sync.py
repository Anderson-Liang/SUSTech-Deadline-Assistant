"""Read the real scheduled sync run and its logs from GitHub Actions."""

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
import re
import subprocess
import sys
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


API = "https://api.github.com"
WORKFLOW = "ddl-sync.yml"
SYNC_STEP = "Apply only after acceptance"
COUNTERS = (
    "create", "update", "advance", "skip", "review", "errors", "blackboard_failed",
    "blackboard_source_missing", "calendar_failed", "blackboard_sync_state_failed",
    "pending_confirmation", "confirmation_errors", "blackboard_source_read", "blackboard_candidates",
    "blackboard_qq_writes",
)
NODE20_WARNING = re.compile(
    r"(?im)^(?=[^\r\n]*\bnode(?:\.js)?\s*20\b)"
    r"[^\r\n]*(?:\bwarning\b|\bdeprecat|no longer supported)"
)


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urlsplit(newurl)
        if target.scheme != "https" or target.username or target.password:
            raise ValueError("GitHub returned an unexpected log redirect.")
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and target.netloc == "api.github.com":
            token = req.get_header("Authorization")
            if token:
                redirected.add_unredirected_header("Authorization", token)
        return redirected


class Actions:
    def __init__(self, repository, token):
        self.path = f"/repos/{repository}/actions"
        self.token = token
        self.opener = build_opener(SafeRedirect())

    def read(self, path):
        request = Request(API + self.path + path, headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "sustech-ddl-sync-monitor",
        })
        request.add_unredirected_header("Authorization", f"Bearer {self.token}")
        with self.opener.open(request, timeout=15) as response:
            return response.read().decode("utf-8", errors="replace")

    def data(self, path):
        return json.loads(self.read(path))


def timestamp(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("ISO timestamp must include a timezone.")
    return result.astimezone(timezone.utc)


def cloudflare_run(actions, workflow_path, since=None):
    params = {"event": "workflow_dispatch", "branch": "main", "per_page": 100}
    if since:
        params["created"] = ">=" + since.isoformat(timespec="seconds").replace("+00:00", "Z")
    selected = None
    for page in range(1, 11):
        params["page"] = page
        result = actions.data(f"{workflow_path}/runs?{urlencode(params)}")
        for run in result["workflow_runs"]:
            if run["display_title"] != "DDL Cloudflare apply":
                continue
            if not since:
                return run
            if selected is None or timestamp(run["created_at"]) < timestamp(selected["created_at"]):
                selected = run
        if page * 100 >= result["total_count"]:
            return selected
    raise ValueError("Too many dispatches. Narrow the time range.")


def skip_fallback(actions, now):
    run = cloudflare_run(actions, f"/workflows/{WORKFLOW}")
    return bool(run and run["conclusion"] == "success"
                and now - timestamp(run["created_at"]) < timedelta(minutes=90))


def run_selection(actions, workflow_path, since, cloudflare=False):
    if cloudflare:
        return cloudflare_run(actions, workflow_path, since)
    params = {"event": "schedule", "per_page": 1}
    if not since:
        return next(iter(actions.data(f"{workflow_path}/runs?{urlencode(params)}")["workflow_runs"]), None)

    params.update(created=f">={since.isoformat(timespec='seconds').replace('+00:00', 'Z')}", per_page=100)
    first = None
    for page in range(1, 11):
        params["page"] = page
        result = actions.data(f"{workflow_path}/runs?{urlencode(params)}")
        if result["total_count"] > 1000:
            raise ValueError("Use a later --since time. GitHub caps this search at 1,000 runs.")
        for run in result["workflow_runs"]:
            if first is None or timestamp(run["created_at"]) < timestamp(first["created_at"]):
                first = run
        if page * 100 >= result["total_count"]:
            return first
    return first


def log_summary(log):
    for line in reversed(log.splitlines()):
        message = re.sub(r"^\d{4}-\d\d-\d\dT\S+Z\s+", "", line).strip()
        if not message.startswith("{"):
            continue
        try:
            decoded = json.loads(message)
        except ValueError:
            continue
        if isinstance(decoded, dict) and decoded.get("mode") == "apply" and type(decoded.get("errors")) is int:
            return {key: decoded[key] for key in COUNTERS if type(decoded.get(key)) is int}
    return None


def inspect(actions, now, since, max_age_minutes, cloudflare=False):
    workflow_path = f"/workflows/{WORKFLOW}"
    workflow = actions.data(workflow_path)
    if workflow["state"] != "active":
        return 1, {"status": "workflow_inactive", "workflow_state": workflow["state"]}
    run = run_selection(actions, workflow_path, since, cloudflare)
    if not run:
        return 1, {"status": "no_cloudflare_run" if cloudflare else "no_scheduled_run"}
    if since and run["run_attempt"] > 1:
        run = actions.data(f"/runs/{run['id']}/attempts/1")

    report = {key: run[key] for key in ("html_url", "head_sha", "created_at", "conclusion", "run_attempt")}
    report["node20_warning"] = None
    stale = not since and now - timestamp(run["created_at"]) > timedelta(minutes=max_age_minutes)
    if run["status"] != "completed":
        report["status"] = "scheduled_run_overdue" if stale else "scheduled_run_pending"
        return (1 if stale else 2), report

    jobs_path = f"/runs/{run['id']}/attempts/{run['run_attempt']}/jobs"
    job = next((job for job in actions.data(jobs_path)["jobs"] if job["name"] == "sync"), None)
    if run["conclusion"] == "skipped" or (job and job["conclusion"] == "skipped"):
        report["status"] = "sync_job_skipped"
        return 1, report
    if not job:
        report["status"] = "sync_job_missing"
        return 1, report

    applied = any(step["name"] == SYNC_STEP and step["conclusion"] == "success" for step in job["steps"])
    failed = run["conclusion"] != "success" or job["conclusion"] != "success" or not applied
    try:
        log = actions.read(f"/jobs/{job['id']}/logs")
    except HTTPError as error:
        report["job_log_http_status"] = error.code
        report["status"] = "sync_failed" if failed else "job_log_unavailable"
        return (1 if failed else 2), report
    report["node20_warning"] = bool(NODE20_WARNING.search(log))
    report["sync_counts"] = counts = log_summary(log)
    if failed:
        report["status"] = "sync_failed"
    elif counts is None:
        report["status"] = "apply_summary_missing"
    elif counts["errors"] or counts.get("confirmation_errors"):
        report["status"] = "sync_errors"
    elif report["node20_warning"]:
        report["status"] = "node20_warning"
    elif counts.get("blackboard_source_read") != 1:
        report["status"] = "blackboard_source_unverified"
    elif any(counts.get(key, -1) < 0 for key in ("blackboard_candidates", "blackboard_qq_writes")):
        report["status"] = "apply_summary_incomplete"
    elif counts.get("pending_confirmation"):
        report["status"] = "qq_confirmation_pending"
    elif stale:
        report["status"] = "scheduled_run_overdue"
    else:
        report["status"] = "verified"
        return 0, report
    return 1, report


def default_repository():
    repository = os.getenv("GITHUB_REPOSITORY")
    if repository:
        return repository
    try:
        remote = subprocess.check_output(["git", "remote", "get-url", "origin"], text=True, stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return None
    match = re.fullmatch(r"(?:https://github\.com/|git@github\.com:)([\w.-]+/[\w.-]+?)(?:\.git)?/?", remote, re.ASCII)
    return match[1] if match else None


def auth_token():
    token = os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN")
    if token:
        return token
    try:
        return subprocess.check_output(
            ["gh", "auth", "token", "--hostname", "github.com"], text=True, stderr=subprocess.DEVNULL, timeout=5
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cloudflare", action="store_true", default=os.getenv("DDL_CLOUDFLARE") == "1",
                        help="Inspect Cloudflare apply dispatches only.")
    parser.add_argument("--fallback", action="store_true", help="Gate the native GitHub schedule.")
    parser.add_argument("--repo", help="GitHub owner/repository. Defaults to the current repository.")
    parser.add_argument("--since", type=timestamp, help="Check the first scheduled run created at or after this ISO timestamp.")
    parser.add_argument("--max-age-minutes", type=int, default=100, help="Maximum age for the latest scheduled run.")
    args = parser.parse_args()
    repository = args.repo or default_repository()
    if not repository or not re.fullmatch(r"[\w.-]+/[\w.-]+", repository, re.ASCII):
        parser.error("provide a GitHub owner/repository using --repo")
    if args.max_age_minutes <= 0:
        parser.error("--max-age-minutes must be positive")

    token = auth_token()
    if not token:
        print(json.dumps({"status": "github_auth_required"}))
        return 2
    try:
        actions = Actions(repository, token)
        now = datetime.now(timezone.utc)
        if args.fallback:
            skip = skip_fallback(actions, now)
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                print(f"skip={str(skip).lower()}", file=output)
            print("Recent Cloudflare sync succeeded. Skipping fallback." if skip else "Running GitHub fallback.")
            return 0
        code, report = inspect(actions, now, args.since, args.max_age_minutes, args.cloudflare)
    except HTTPError as error:
        code, report = 2, {"status": "github_http_error", "http_status": error.code}
    except (URLError, TimeoutError):
        code, report = 2, {"status": "github_unreachable"}
    except (KeyError, TypeError, ValueError):
        code, report = 2, {"status": "github_response_unusable"}
    if args.fallback:
        print("::warning::Cannot verify Cloudflare status. Running the normal scheduled sync.")
        return 0
    print(json.dumps(report, sort_keys=True))
    return code


if __name__ == "__main__":
    sys.exit(main())
