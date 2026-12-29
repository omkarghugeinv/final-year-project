"""Department account provisioning behind the workspace OAuth2 gateway."""
import io
import json
import os
import re
import secrets
import smtplib
import ssl
import zipfile
from email.message import EmailMessage
from http import HTTPStatus
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from openpyxl import load_workbook

CLIENT = "dda25fba-5838-4810-8ff5-f2c652f473a0"
ROLES = {
    "student": "3e2ea333-0cb9-47b7-8deb-e1693911307f",
    "teacher": "64874594-c151-4652-ac52-185e3056e021",
}
FIELDS = ["first name", "last name", "email"]
HEADERS = {"User-Agent": "DepartmentWorkspace/1.0 (+https://workspace.xplain.in)"}


def admin_emails():
    return {s.strip().lower() for s in os.getenv("USER_ADMIN_EMAILS", "").split(",") if s.strip()}


def validate(first, last, email):
    if not all(isinstance(v, str) for v in (first, last, email)):
        raise ValueError("Enter text in all three columns.")
    first, last, email = first.strip(), last.strip(), email.strip().lower()
    for name in (first, last):
        if not 1 <= len(name) <= 100 or not name[0].isalpha() or not name.isprintable() or any(c in name for c in "<>"):
            raise ValueError("Check first and last name.")
    if len(email) > 254 or not re.fullmatch(r"[a-z0-9][a-z0-9._+%-]{0,63}@[a-z0-9-]+(?:[.][a-z0-9-]+)+", email) or ".." in email:
        raise ValueError("Check email address.")
    if email in admin_emails():
        raise ValueError("Reserved administrator address.")
    return dict(firstName=first, lastName=last, email=email)


def preview(content):
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if len(archive.infolist()) > 150 or sum(i.file_size for i in archive.infolist()) > 12_000_000:
                raise ValueError
        book = load_workbook(io.BytesIO(content), read_only=True, keep_links=False)
        try:
            sheet = book.worksheets[0]
            sheet.reset_dimensions()
            rows = list(sheet.iter_rows(max_col=4, max_row=502, values_only=True))
            if len(rows) >= 502 or any(r[3] is not None for r in rows):
                return 400, {"message": "Use only three columns and up to 500 students."}
        finally:
            book.close()
    except Exception:
        return 400, {"message": "Upload a valid, unencrypted .xlsx file up to 2 MB."}
    if not rows or [str(v).strip().lower() for v in rows[0][:3]] != FIELDS:
        return 400, {"message": "Row 1 must be First Name, Last Name, Email, in that order."}
    records, seen = [], set()
    for number, row in enumerate(rows[1:], 2):
        if all(v is None for v in row):
            continue
        try:
            person = validate(*row[:3])
            if person["email"] in seen:
                raise ValueError("Duplicate email in this file.")
            seen.add(person["email"])
            records.append(dict(person, row=number))
        except ValueError as error:
            records.append(dict(row=number, error=str(error)))
    if not records:
        return 400, {"message": "No students found on the first sheet."}
    return 200, {"rows": records}


def welcome_email(recipient, role, password):
    sender = os.getenv("SMTP_USER", "").strip()
    app_password = os.getenv("SMTP_APP_PASSWORD", "")
    if not sender or not app_password:
        return "unconfigured"
    try:
        host = os.getenv("SMTP_HOST") or "smtp.gmail.com"
        port = int(os.getenv("SMTP_PORT") or "465")
        if host.lower() == "smtp.gmail.com":
            app_password = app_password.replace(" ", "")
        message = EmailMessage()
        message["From"] = sender
        message["To"] = recipient
        message["Subject"] = "Your Department Workspace account"
        message.set_content(
            f"Your {role} account is ready.\n\n"
            f"User ID: {recipient}\nTemporary password: {password}\n\n"
            "1. Go to https://workspace.xplain.in/ and sign in with the details above.\n"
            "2. On Update password, enter a new password in both fields and select Submit.\n"
            "3. Use your new password for future sign-ins.\n\n"
            "Keep this email private. If you did not expect this account, contact your department administrator."
        )
        context = ssl.create_default_context()
        if port == 465:
            server = smtplib.SMTP_SSL(host, port, timeout=8, context=context)
        else:
            server = smtplib.SMTP(host, port, timeout=8)
        try:
            if port != 465:
                server.starttls(context=context)
            server.login(sender, app_password)
            server.send_message(message, from_addr=sender, to_addrs=[recipient])
        finally:
            server.close()
        return "sent"
    except Exception:
        # Account creation already succeeded. Never expose SMTP diagnostics or credentials.
        return "unconfirmed"


def provision(person, role):
    secret = os.environ.get("USER_ADMIN_SECRET", "")
    origin = os.environ.get("LOGIN_ORIGIN", "").rstrip("/")
    if not secret or origin != "https://login.xplain.in":
        return 503, {"message": "Account creation is awaiting Keycloak configuration."}
    data = urlencode(dict(client_id="workspace-provisioning", client_secret=secret,
                          grant_type="client_credentials")).encode()
    request = Request(origin + "/realms/department/protocol/openid-connect/token", data, HEADERS)
    with urlopen(request, timeout=10) as response:
        token = json.load(response)["access_token"]
    headers = {**HEADERS, "Authorization": "Bearer " + token, "Content-Type": "application/json"}
    users = origin + "/admin/realms/department/users"

    def send(path, payload, method="POST"):
        req = Request(users + path, json.dumps(payload).encode(), headers, method=method)
        with urlopen(req, timeout=12) as response:
            return response.headers.get("Location", "")

    password = "Aa7!" + secrets.token_urlsafe(15)
    account = dict(person, username=person["email"], enabled=False, emailVerified=True,
                   credentials=[dict(type="password", value=password, temporary=True)])
    try:
        location = send("", account)
    except HTTPError as error:
        if error.code == 409:
            return 409, {"message": "Already exists. Skipped."}
        if error.code == 400:
            return 400, {"message": "Keycloak rejected the account details."}
        raise
    user_id = urlsplit(location).path.rsplit("/", 1)[-1]
    if not re.fullmatch(r"[0-9a-f-]{36}", user_id):
        raise RuntimeError("Missing account identifier")
    path = "/" + user_id
    try:
        send(path + "/role-mappings/clients/" + CLIENT, [{"id": ROLES[role], "name": role}])
        send(path, {"enabled": True}, "PUT")
    except OSError:
        return 502, {"message": "Setup incomplete. Check this account in Keycloak before retrying."}
    delivery = welcome_email(person["email"], role, password)
    if delivery == "sent":
        return 201, {"delivery": delivery}
    return 201, {"delivery": delivery, "password": password}


def handle(env):
    path = env["PATH_INFO"]
    method = env["REQUEST_METHOD"]
    email = env.get("HTTP_X_FORWARDED_EMAIL", "").strip().lower()
    admin = email in admin_emails()
    if path == "/users/api/access" and method == "GET":
        return 200, {"admin": admin}
    if not admin:
        return 403, {"message": "Workspace administrator access required."}
    if path == "/users" and method == "GET":
        return 200, Path(__file__).with_name("users.html").read_bytes()
    if method != "POST" or path not in ("/users/api/preview", "/users/api/create"):
        return 404, {}
    if not env.get("HTTP_ORIGIN") or env["HTTP_ORIGIN"] != os.getenv("APP_ORIGIN") or env.get("HTTP_X_WORKSPACE") != "users":
        return 403, {"message": "Use the workspace Users page."}
    size = int(env.get("CONTENT_LENGTH") or 0)
    if not 0 < size <= (2_097_152 if path.endswith("/preview") else 4096):
        return 413, {"message": "Check the upload size. Maximum 2 MB."}
    content = env["wsgi.input"].read(size)
    if path.endswith("/preview"):
        return preview(content)
    data = json.loads(content)
    if not isinstance(data, dict) or data.get("role") not in ("student", "teacher") or data.get("verified") is not True:
        return 400, {"message": "Confirm the email address and choose a valid role."}
    person = validate(data.get("firstName"), data.get("lastName"), data.get("email"))
    return provision(person, data["role"])


def application(env, start):
    try:
        code, body = handle(env)
    except (json.JSONDecodeError, UnicodeError):
        code, body = 400, {"message": "Invalid request."}
    except ValueError as error:
        code, body = 400, {"message": str(error)}
    except (OSError, RuntimeError, KeyError):
        code, body = 502, {"message": "Keycloak could not confirm creation. Check the account before retrying."}
    html = isinstance(body, bytes)
    start(f"{code} {HTTPStatus(code).phrase}", [
        ("Content-Type", "text/html; charset=utf-8" if html else "application/json"),
        ("Cache-Control", "no-store"), ("X-Frame-Options", "DENY"),
        ("Referrer-Policy", "no-referrer"), ("X-Content-Type-Options", "nosniff")])
    return [body if html else json.dumps(body).encode()]
