"""Innovation submissions. Only reachable through the authenticated workspace proxy."""
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
import base64
import io
import json
import os
import re
import sqlite3
import socket
import ssl
import stat
import subprocess
import tempfile
import time
import uuid
import zipfile
from urllib.parse import unquote, parse_qs
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

MAX_UPLOAD = 16 * 1024 * 1024
REPO = r"[A-Za-z0-9_-][A-Za-z0-9_.-]*/[A-Za-z0-9_-][A-Za-z0-9_.-]*"
RESERVED = set(("www workspace login coolify api admin auth sso oauth keycloak accounts mail smtp imap pop "
                "webmail autodiscover autoconfig ns ns1 ns2 dns ftp ssh vpn status support staging dev "
                "analytics certificates certificate pipeline innovation apps dashboard proxy localhost").split())


def next_slug(db, label):
    stem = re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")[:60].rstrip("-") or "project"
    if stem.startswith(("innovation-", "xn--")):
        stem = "app-" + stem
    suffix = ""
    number = 1
    while True:
        candidate = stem[:63-len(suffix)].rstrip("-") + suffix
        if candidate not in RESERVED and not db.execute("SELECT 1 FROM addresses WHERE slug=?", (candidate,)).fetchone():
            return candidate
        number += 1
        suffix = "-" + str(number)


def provider(base, path, token, data=None, method=None):
    req = Request(base + path, data=json.dumps(data).encode() if data is not None else None,
                  headers={"User-Agent": "DepartmentWorkspace/1.0 (+https://workspace.xplain.in)", "Authorization":"Bearer "+token,"Content-Type":"application/json"}, method=method)
    with urlopen(req, timeout=25) as response:
        return json.load(response)


def setting(key):
    value = os.environ.get(key, "").strip()
    if not value:
        raise RuntimeError("Administrator setup required: " + key)
    return value


def automatic_settings(files, package):
    if not isinstance(package, dict):
        return {}
    scripts = package.get("scripts", {})
    if not isinstance(scripts, dict) or scripts.get("start"):
        return {}
    if any(name in files for name in ("Dockerfile", "requirements.txt", "pyproject.toml", "go.mod", "composer.json", "Gemfile")):
        return {}
    if scripts.get("build") == "astro build" and not any(
        name.startswith("@astrojs/") and name.split("/")[-1] in ("node", "vercel", "netlify", "cloudflare")
        for section in ("dependencies", "devDependencies") for name in (package.get(section) or {})
    ):
        return {"is_static": True, "publish_directory": "/dist", "ports_exposes": "80"}
    if "index.html" in files and (not scripts.get("build") or package.get("name") == "staticrypt"):
        return {"build_pack": "static", "ports_exposes": "80"}
    return {}


def public_settings(repo, branch):
    from urllib.parse import quote
    base = "https://api.github.com/repos/" + repo.removeprefix("https://github.com/") + "/contents"
    ref = "?ref=" + quote(branch, safe="")
    def read(path):
        req = Request(base + path + ref, headers={"User-Agent": "Innovation-workspace"})
        with urlopen(req, timeout=8) as response:
            return json.load(response)
    try:
        files = {item["name"] for item in read("") if item["type"] == "file"}
        package = json.loads(base64.b64decode(read("/package.json")["content"])) if "package.json" in files else {}
        return automatic_settings(files, package)
    except (OSError, ValueError, KeyError, TypeError):
        return {}


def stage_archive(data, submission, detect):
    repo = setting("ZIP_STAGING_REPO")
    if not re.fullmatch(REPO, repo):
        raise RuntimeError("Check ZIP_STAGING_REPO.")
    token = setting("ZIP_STAGING_TOKEN")
    with tempfile.TemporaryDirectory() as tmp, zipfile.ZipFile(io.BytesIO(data)) as archive:
        root = Path(tmp)
        files = [i for i in archive.infolist() if not i.is_dir()]
        if not files or len(files) > 3000 or sum(i.file_size for i in files) > 64 * 1024**2:
            raise ValueError("Use up to 3,000 files and 64 MiB uncompressed.")
        names = [i.filename.split("/") for i in files]
        strip = all(len(p) > 1 and p[0] == names[0][0] for p in names)
        for entry, parts in zip(files, names):
            if (any(p in ("", ".", "..") or p.lower() in (".git", ".github", ".gitmodules")
                    or not re.fullmatch(r"[\w. @+()=-]+", p) for p in parts)
                    or stat.S_ISLNK(entry.external_attr >> 16) or entry.flag_bits & 1):
                raise ValueError("Archive contains an unsupported path, link or encrypted entry.")
            target = root.joinpath(*(parts[1:] if strip else parts))
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb") as f:
                f.write(archive.read(entry))
            if entry.external_attr >> 16 & 0o111:
                target.chmod(0o755)
        def git(*args, extra=None):
            subprocess.run(["git", *args], cwd=root, check=True, timeout=90,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                           env={**os.environ, **(extra or {})})
        git("init", "-q")
        git("add", "-f", "--", ".")
        git("-c", "user.name=Innovation", "-c", "user.email=innovation@localhost",
            "commit", "-qm", "Student submission")
        auth = base64.b64encode(("x-access-token:" + token).encode()).decode()
        branch = "innovation/" + submission
        git("push", "https://github.com/" + repo + ".git", "HEAD:refs/heads/" + branch,
            extra={"GIT_CONFIG_COUNT":"1", "GIT_CONFIG_KEY_0":"http.https://github.com/.extraHeader",
                   "GIT_CONFIG_VALUE_0":"Authorization: Basic " + auth, "GIT_TERMINAL_PROMPT":"0"})
        settings = {}
        if detect:
            files = {entry.name for entry in root.iterdir() if entry.is_file()}
            try:
                package = json.loads((root / "package.json").read_bytes()) if "package.json" in files else {}
                settings = automatic_settings(files, package)
            except (ValueError, TypeError):
                pass
        return repo, branch, settings


def submission_message(state):
    if state == "Another build is in progress":
        return "A version is already building. Wait for it to finish before redeploying."
    if state in ("accepted", "Accepted by Coolify"):
        return "Accepted by server"
    if state == "Submitting":
        return "Submitting"
    if state == "Invalid source archive":
        return "Check the ZIP file and try again."
    if state == "unconfirmed" or state.startswith("Outcome unknown"):
        return "Deployment could not be confirmed. Check your submissions before trying again."
    return "Deployment request failed. Contact the workspace administrator if this continues."


def deployment_status(value):
    phase, _, health = (value or "").partition(":")
    if phase == "running":
        if health == "unhealthy":
            return "Unhealthy"
        return "Starting" if health == "starting" else "Running"
    return {"exited": "Stopped", "restarting": "Restarting", "paused": "Paused"}.get(phase, "Pending")


def application_status(base, resource, headers):
    def read(path):
        with urlopen(Request(base + path, headers={**headers, "User-Agent": "DepartmentWorkspace/1.0 (+https://workspace.xplain.in)"}), timeout=8) as response:
            return json.load(response)

    app = read("/applications/" + resource)
    status = deployment_status(app.get("status"))
    if status in ("Pending", "Stopped"):
        history = read("/deployments/applications/" + resource + "?take=1")
        deployments = history["deployments"]
        if deployments:
            latest = deployments[0]
            phase = latest["status"]
            status = {"queued": "Queued", "in_progress": "Building", "failed": "Build failed",
                      "cancelled": "Cancelled", "cancelled-by-user": "Cancelled"}.get(phase, status)
            if phase == "finished" and latest.get("updated_at"):
                try:
                    finished = datetime.fromisoformat(latest["updated_at"].replace("Z", "+00:00"))
                    age = (datetime.now(timezone.utc) - finished).total_seconds()
                    if 0 <= age < 90:
                        status = "Build finished. Checking startup"
                except (ValueError, TypeError):
                    pass
        else:
            status = "Waiting for deployment"
    link = public_url(app)
    if status == "Running" and link and not initial_https_ready(link):
        return {"status": "Preparing HTTPS", "url": ""}
    return {"status": status, "url": link}


@lru_cache(maxsize=1024)
def verify_initial_certificate(host):
    # Cache successful first handshakes. Exceptions leave the hostname eligible for retry.
    context = ssl.create_default_context()
    with socket.create_connection((host, 443), timeout=2) as connection:
        with context.wrap_socket(connection, server_hostname=host):
            return True


def initial_https_ready(url):
    match = re.fullmatch(r"https://([a-z0-9-]+\.xplain\.in)/?", url)
    if not match:
        return True
    try:
        return verify_initial_certificate(match[1])
    except OSError:
        return False


def submit(env, student):
    if env.get("HTTP_ORIGIN") != setting("APP_ORIGIN") or env.get("HTTP_X_INNOVATION") != "submit":
        return 403, {"message":"Submit from the workspace form."}
    length = int(env.get("CONTENT_LENGTH") or 0)
    if not 0 < length <= MAX_UPLOAD:
        return 413, {"message":"Select a project up to 16 MiB."}
    ident = str(uuid.UUID(env.get("HTTP_X_REQUEST_ID", "")))
    label = env.get("HTTP_X_PROJECT", "").strip()
    port = int(env.get("HTTP_X_PORT", "0"))
    pack = env.get("HTTP_X_BUILD", "")
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9 _-]{0,59}", label) or not 1 <= port <= 65535 or pack not in ("nixpacks","dockerfile","static"):
        raise ValueError("Check the project name, build method and port.")
    base = setting("COOLIFY_API_URL").rstrip("/")
    if not base.startswith("https://"):
        raise RuntimeError("COOLIFY_API_URL must use HTTPS.")
    token = setting("COOLIFY_TOKEN")
    payload = dict(project_uuid=setting("COOLIFY_PROJECT_UUID"), server_uuid=setting("COOLIFY_SERVER_UUID"),
                   environment_name=setting("COOLIFY_ENVIRONMENT"), name=label+"-"+ident[:8],
                   ports_exposes=str(port), build_pack=pack, instant_deploy=True,
                   domains=f"https://innovation-{ident}.xplain.in",
                   is_auto_deploy_enabled=False, limits_memory="512m", limits_cpus="0.5")
    content = env["wsgi.input"].read(length)
    archive = env.get("CONTENT_TYPE") == "application/zip"
    endpoint = "public"
    if archive:
        payload["github_app_uuid"] = setting("COOLIFY_GITHUB_APP_UUID")
        setting("ZIP_STAGING_REPO")
        setting("ZIP_STAGING_TOKEN")
        endpoint = "private-github-app"
    else:
        repo = content.decode().strip().removesuffix("/").removesuffix(".git")
        if not re.fullmatch("https://github.com/" + REPO, repo):
            raise ValueError("Enter a public GitHub repository URL.")
        branch = env.get("HTTP_X_BRANCH", "")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_./-]{0,120}", branch) or ".." in branch:
            raise ValueError("Enter a valid branch.")
        payload.update(git_repository=repo, git_branch=branch)
    parent = env.get("HTTP_X_PREVIOUS_SUBMISSION", "")
    filename = unquote(env.get("HTTP_X_ARCHIVE_NAME", "")).replace("\\", "/").split("/")[-1][:255]
    details = dict(source="zip" if archive else "github", repository="" if archive else repo,
                   branch="" if archive else branch, filename=filename if archive else "",
                   build=pack, port=port, submitted=datetime.now(timezone.utc).isoformat())
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        project = ident
        if parent:
            previous = db.execute("SELECT d.project FROM details d JOIN jobs j ON j.id=d.id "
                                  "WHERE d.id=? AND j.student=?", (parent, student)).fetchone()
            if not previous:
                return 404, {"message":"Previous submission not found."}
            project = previous[0]
        address = db.execute("SELECT slug, resource, busy FROM addresses WHERE project=?", (project,)).fetchone()
        if address and address[2] > time.time():
            return 409, {"message":"A deployment request for this project is already being submitted."}
        named = bool(address or not parent)
        existing = address[1] if address else ""
        slug = address[0] if address else next_slug(db, label)
        if named:
            details["url"] = "https://" + slug + ".xplain.in"
        cursor = db.execute("INSERT OR IGNORE INTO jobs VALUES (?,?,?,?,?)",
                            (ident, student, label, "Submitting", ""))
        if not cursor.rowcount:
            return 409, {"message":"This request is already recorded. Check your submissions."}
        if named:
            db.execute("INSERT INTO addresses(project,slug,busy) VALUES (?,?,?) "
                       "ON CONFLICT(project) DO UPDATE SET busy=excluded.busy", (project,slug,int(time.time())+240))
        db.execute("INSERT INTO details VALUES (?,?,?)", (ident, project, json.dumps(details)))
    try:
        if archive:
            repo, branch, settings = stage_archive(content, ident, pack == "nixpacks")
            payload.update(settings)
            payload.update(git_repository=repo, git_branch=branch)
        elif pack == "nixpacks":
            payload.update(public_settings(repo, branch))
        details.update(effective_build=payload["build_pack"], effective_port=payload["ports_exposes"],
                       publish_directory=payload.get("publish_directory", ""))
        if named:
            payload.update(domains=details["url"], instant_deploy=False, health_check_enabled=True,
                           health_check_path="/", health_check_port=payload["ports_exposes"])
        if existing:
            latest = provider(base, "/deployments/applications/"+existing+"?take=1", token)["deployments"]
            if latest and latest[0]["status"] in ("queued","in_progress"):
                raise BlockingIOError("Deployment in progress")
            for key in ("project_uuid","server_uuid","environment_name"):
                payload.pop(key)
            payload.setdefault("is_static",False)
            payload.setdefault("publish_directory","/")
            provider(base,"/applications/"+existing,token,payload,"PATCH")
            resource = existing
        else:
            resource = provider(base,"/applications/"+endpoint,token,payload)["uuid"]
        if named:
            with database() as db:
                db.execute("UPDATE addresses SET resource=? WHERE project=?", (resource,project))
            deployment = provider(base,"/deploy?uuid="+resource,token,{"uuid":resource},"POST")["deployments"][0]
            details["deployment"] = deployment["deployment_uuid"]
        state = "accepted"
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, KeyError, IndexError, zipfile.BadZipFile) as exc:
        resource = ""
        if isinstance(exc, BlockingIOError):
            state = "Another build is in progress"
        elif isinstance(exc, HTTPError):
            state = "Server rejected request (HTTP %s)" % exc.code
        elif isinstance(exc, (URLError, TimeoutError, KeyError)):
            state = "unconfirmed"
        elif isinstance(exc, (ValueError, zipfile.BadZipFile)):
            state = "Invalid source archive"
        else:
            state = "Submission failed; check source and server configuration"
    with database() as db:
        if named:
            db.execute("UPDATE addresses SET busy=0 WHERE project=?", (project,))
        db.execute("UPDATE details SET config=? WHERE id=?", (json.dumps(details), ident))
        db.execute("UPDATE jobs SET state=?, resource=? WHERE id=?", (state,resource,ident))
    return (202 if resource else 422), {"message": submission_message(state)}


@contextmanager
def database():
    db = sqlite3.connect(os.environ.get("INNOVATION_DB","/data/jobs.db"), timeout=10)
    db.execute("CREATE TABLE IF NOT EXISTS jobs (id TEXT PRIMARY KEY, student TEXT, label TEXT, state TEXT, resource TEXT)")
    db.execute("CREATE TABLE IF NOT EXISTS details (id TEXT PRIMARY KEY, project TEXT NOT NULL, config TEXT NOT NULL)")
    db.execute("CREATE TABLE IF NOT EXISTS addresses (project TEXT PRIMARY KEY, slug TEXT NOT NULL UNIQUE, "
               "resource TEXT NOT NULL DEFAULT '', busy INTEGER NOT NULL DEFAULT 0)")
    try:
        with db:
            yield db
    finally:
        db.close()


def deployed_apps():
    with database() as db:
        db.execute("CREATE TABLE IF NOT EXISTS published (resource TEXT PRIMARY KEY, url TEXT NOT NULL)")
        jobs = db.execute("SELECT resource, label, COALESCE(d.project,j.id) FROM jobs j "
                          "LEFT JOIN details d ON d.id=j.id WHERE resource <> '' ORDER BY j.rowid DESC").fetchall()
        if not jobs:
            return 200, {"apps": []}
    req = Request(setting("COOLIFY_API_URL").rstrip("/") + "/applications",
                  headers={"User-Agent": "DepartmentWorkspace/1.0 (+https://workspace.xplain.in)", "Authorization": "Bearer " + setting("COOLIFY_TOKEN")})
    stale = False
    try:
        with urlopen(req, timeout=8) as response:
            resources = {app["uuid"]: app for app in json.load(response)}
    except (OSError, ValueError, KeyError):
        stale = True
    ready_urls = {}
    if not stale:
        for resource, _, _ in jobs:
            app = resources.get(resource, {})
            url = public_url(app)
            if url and deployment_status(app.get("status")) == "Running" and initial_https_ready(url):
                ready_urls[resource] = url
    with database() as db:
        if not stale:
            for resource, _, _ in jobs:
                url = ready_urls.get(resource)
                if url:
                    db.execute("INSERT OR REPLACE INTO published VALUES (?, ?)", (resource, url))
                else:
                    db.execute("DELETE FROM published WHERE resource=?", (resource,))
        urls = dict(db.execute("SELECT resource, url FROM published"))
    apps = {}
    for resource, name, project in jobs:
        if resource in urls and project not in apps:
            apps[project] = {"name": name, "url": urls[resource]}
    return 200, {"apps": list(apps.values()), "stale": stale}


def public_url(app):
    for domain in (app.get("fqdn") or "").split(","):
        if re.fullmatch(r"https?://[A-Za-z0-9.-]+(?::[0-9]+)?/?", domain.strip()):
            return domain.strip()
    return ""


import accounts


def application(env, start):
    if env["PATH_INFO"] == "/users" or env["PATH_INFO"].startswith("/users/api/"):
        return accounts.application(env, start)
    student = env.get("HTTP_X_FORWARDED_EMAIL")
    try:
        if not student:
            code, result = 401, {"message":"Sign in through the workspace."}
        elif env["REQUEST_METHOD"] == "GET" and env["PATH_INFO"] == "/innovation/api/address":
            label = parse_qs(env.get("QUERY_STRING","")).get("name",[""])[0][:60]
            with database() as db:
                code, result = 200, {"url":"https://"+next_slug(db,label)+".xplain.in"}
        elif env["REQUEST_METHOD"] == "GET" and env["PATH_INFO"] == "/innovation/api/apps":
            code, result = deployed_apps()
        elif env["REQUEST_METHOD"] == "GET" and env["PATH_INFO"].startswith("/innovation/api/submissions/"):
            submission_id = env["PATH_INFO"].rsplit("/", 1)[-1]
            with database() as db:
                owned = db.execute("SELECT resource,d.config FROM jobs j LEFT JOIN details d ON d.id=j.id "
                                   "WHERE student=? AND j.id=? AND resource<>''",
                                   (student, submission_id)).fetchone()
            if not owned:
                code, result = 404, {"message":"Submission not found."}
            else:
                base = setting("COOLIFY_API_URL").rstrip("/")
                try:
                    token = setting("COOLIFY_TOKEN")
                    config = json.loads(owned[1] or "{}")
                    phase = None
                    if config.get("deployment"):
                        job = provider(base,"/deployments/"+config["deployment"],token)
                        phase = {"queued":"Queued","in_progress":"Building","failed":"Build failed",
                                 "cancelled-by-user":"Cancelled","cancelled":"Cancelled"}.get(job["status"])
                    result = {"status":phase,"url":""} if phase else application_status(base, owned[0], {"Authorization": "Bearer " + token})
                    code = 200
                except (OSError, ValueError, KeyError, TypeError):
                    code, result = 502, {"message":"Deployment status is currently unavailable."}
        elif env["PATH_INFO"] != "/innovation/api/submissions":
            code, result = 404, {}
        elif env["REQUEST_METHOD"] == "GET":
            with database() as db:
                rows = db.execute("SELECT label,state,resource,j.id,d.config FROM jobs j LEFT JOIN details d ON d.id=j.id "
                                  "WHERE student=? ORDER BY j.rowid DESC LIMIT 50",(student,)).fetchall()
            code, result = 200, {"jobs":[(name, submission_message(state), ident if resource else "",
                                          dict(json.loads(config), id=ident) if config else None)
                                         for name, state, resource, ident, config in rows]}
        elif env["REQUEST_METHOD"] == "POST":
            if student.strip().casefold() != "support@xplain.in":
                code, result = 403, {"message":"Deployment is restricted to the demo account."}
            else:
                code, result = submit(env, student)
        else:
            code, result = 405, {}
    except ValueError:
        code, result = 400, {"message":"Check the project details and source."}
    except RuntimeError:
        code, result = 503, {"message":"Deployment service is unavailable. Contact the workspace administrator."}
    from http import HTTPStatus
    start(str(code)+" "+HTTPStatus(code).phrase,[("Content-Type","application/json"),("Cache-Control","no-store")])
    return [json.dumps(result).encode()]
