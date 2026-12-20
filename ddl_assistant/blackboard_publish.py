"""Publish the validated map to a data-only Git branch."""
import json
import os
import re
import subprocess
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import Request, build_opener

from sync_demo import NoRedirect

from .blackboard_course_map import MAP_FILENAME, MAX_MAP_BYTES, decode_course_map, encode_course_map
from .model import Semester

MAP_BRANCH = "blackboard-course-map"
MAP_REF = f"refs/heads/{MAP_BRANCH}"
PUBLISH_MARKER = Path("config/blackboard-course-map.publish.local")
LOCAL_GIT_PATH = Path("config/blackboard-git.local")
GITHUB_ORIGIN = re.compile(r"https://github\.com/([A-Za-z0-9-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?")


def _configured_git(root: Path) -> str:
    try:
        with (root / LOCAL_GIT_PATH).open(encoding="utf-8") as source:
            local_path = source.read(4097).strip()
    except (OSError, UnicodeError):
        return "git"
    if len(local_path) > 4096 or any(char in local_path for char in "\r\n\0"):
        return "git"
    path = Path(local_path)
    if (path.is_absolute() and path.name.casefold() == "git.exe" and
            (os.name != "nt" or re.fullmatch(r"[A-Za-z]:", path.drive)) and path.is_file()):
        return str(path)
    return "git"


def _git(root: Path, *args, data=None, allowed=(0,), executable="git"):
    environment = {key: value for key, value in os.environ.items()
                   if key not in {"GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR",
                                  "GIT_CURL_VERBOSE", "GIT_ASKPASS", "SSH_ASKPASS"}
                   and not key.startswith(("GIT_TRACE", "GCM_TRACE"))}
    environment.update(GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="never")
    result = subprocess.run(
        [executable, "-C", str(root), "-c", "http.followRedirects=false", "-c", "core.askPass=", *args],
        env=environment, input=data if data is not None else b"", capture_output=True, timeout=20,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if result.returncode not in allowed:
        raise ValueError("Git operation failed")
    return result


def _private_origin(root: Path, *, executable="git") -> str:
    git = partial(_git, root, executable=executable)
    fetch_url = git("remote", "get-url", "origin").stdout.decode("utf-8").strip()
    push_url = git("remote", "get-url", "--push", "origin").stdout.decode("utf-8").strip()
    fetch = GITHUB_ORIGIN.fullmatch(fetch_url)
    push = GITHUB_ORIGIN.fullmatch(push_url)
    if not fetch or not push or fetch[1].casefold() != push[1].casefold():
        raise ValueError("A private GitHub HTTPS origin is required")
    repository = fetch[1]
    credential_request = f"protocol=https\nhost=github.com\npath={repository}.git\n\n".encode()
    credential = git("credential", "fill", data=credential_request).stdout.decode("utf-8")
    secret = dict(line.split("=", 1) for line in credential.splitlines() if "=" in line).get("password")
    if not secret or not re.fullmatch(r"[!-~]{1,1024}", secret):
        raise ValueError("No cached GitHub credential")
    request = Request(
        f"https://api.github.com/repos/{repository}",
        headers={"Accept": "application/vnd.github+json", "Authorization": f"Bearer {secret}"},
    )
    with build_opener(NoRedirect()).open(request, timeout=12) as response:
        data = response.read(128_001)
    if len(data) > 128_000:
        raise ValueError("Invalid GitHub repository metadata")
    summary = json.loads(data)
    if (not isinstance(summary, dict) or summary.get("visibility") != "private"
            or str(summary.get("full_name", "")).casefold() != repository.casefold()
            or summary.get("default_branch") == MAP_BRANCH):
        raise ValueError("A private GitHub origin with a separate default branch is required")
    return push_url


def _published_map(git, semester):
    tree = git("ls-tree", "FETCH_HEAD").stdout.decode("utf-8").splitlines()
    if (len(tree) != 1
            or not re.fullmatch(r"100644 blob [a-f0-9]{40,64}\t" + re.escape(MAP_FILENAME), tree[0])):
        raise ValueError("Unexpected files on Blackboard course map branch")
    object_ref = f"FETCH_HEAD:{MAP_FILENAME}"
    size = int(git("cat-file", "-s", object_ref).stdout)
    if size > MAX_MAP_BYTES:
        raise ValueError("Published course map is too large")
    term, courses = decode_course_map(git("cat-file", "blob", object_ref).stdout)
    return courses if term == semester.semester_id else {}


def publish_to_branch(remote: str, semester: Semester, courses: dict[str, str], *, executable="git") -> str:
    if not courses:
        return "unchanged"
    with TemporaryDirectory(prefix="sustech-blackboard-git-") as directory:
        root = Path(directory)
        git = partial(_git, root, executable=executable)
        git("init", "--quiet", "--template=")
        found = git("ls-remote", "--exit-code", "--heads", remote, MAP_REF, allowed=(0, 2))
        if found.returncode == 0:
            git("fetch", "--quiet", "--no-tags", remote, MAP_REF)
            previous = _published_map(git, semester)
            if any(previous[key] != courses[key] for key in previous.keys() & courses.keys()):
                raise ValueError("Conflicting published course labels")
            merged = previous | courses
            if previous == merged:
                return "unchanged"
            git("checkout", "--quiet", "--detach", "FETCH_HEAD")
        else:
            merged = courses
        (root / MAP_FILENAME).write_bytes(encode_course_map(semester, merged))
        git("add", "--", MAP_FILENAME)
        git("-c", "user.name=SUSTech Deadline Assistant", "-c",
             "user.email=blackboard-course-map@users.noreply.github.com",
             "-c", "core.hooksPath=.git/hooks", "commit", "--quiet", "--no-gpg-sign", "-m",
             "Update Blackboard course map")
        git("push", "--quiet", remote, f"HEAD:{MAP_REF}")
    return "published"


def publish_course_map(root: Path, semester: Semester, courses: dict[str, str]) -> str:
    executable = _configured_git(root)
    remote = _private_origin(root, executable=executable)
    return publish_to_branch(remote, semester, courses, executable=executable)
