#!/usr/bin/env python3
"""Grafana MCP server that authenticates with your own Grafana login.

No service-account token or API key is needed. On first use the server opens a
dedicated Chromium window (its own profile), you log in as usual, and the server
reads the `grafana_session` cookie through the Chrome DevTools protocol. It then
keeps that session alive by rotating the cookie the same way the Grafana web UI
does (POST /api/user/auth-tokens/rotate).

Standard library only, Python 3.9+. Read-only: no tool writes to Grafana.

Usage:
    GRAFANA_URL=https://grafana.example.com python3 grafana_mcp.py          # MCP server (stdio)
    GRAFANA_URL=https://grafana.example.com python3 grafana_mcp.py login    # log in now
    GRAFANA_URL=https://grafana.example.com python3 grafana_mcp.py status   # check the session
    python3 grafana_mcp.py logout                                           # forget the session
"""

import base64
import contextlib
import fcntl
import json
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

VERSION = "0.1.0"

GRAFANA_URL = os.environ.get("GRAFANA_URL", "").rstrip("/")
STATE_DIR = os.path.expanduser(os.environ.get("GRAFANA_MCP_DIR", "~/.config/grafana-mcp"))


def session_file_for(url):
    """One session file per Grafana host, so several Grafanas can be registered side by side."""
    netloc = urllib.parse.urlparse(url).netloc.lower() or "default"
    return os.path.join(STATE_DIR, "sessions", re.sub(r"[^a-z0-9.-]", "_", netloc) + ".json")


SESSION_FILE = session_file_for(GRAFANA_URL)
# Login browser profile. Shared by default, so one SSO sign-in covers every Grafana.
# Set GRAFANA_MCP_PROFILE to give a Grafana its own profile, e.g. one that needs a different SSO account.
_PROFILE_NAME = re.sub(r"[^A-Za-z0-9._-]", "_", os.environ.get("GRAFANA_MCP_PROFILE", "").strip())
PROFILE_DIR = os.path.join(STATE_DIR, "browser-profile" + ("-" + _PROFILE_NAME if _PROFILE_NAME else ""))
LOGIN_TIMEOUT = int(os.environ.get("GRAFANA_MCP_LOGIN_TIMEOUT", "300"))
MAX_OUTPUT = int(os.environ.get("GRAFANA_MCP_MAX_OUTPUT", "60000"))
COOKIE_NAME = "grafana_session"
EXPIRY_COOKIE_NAME = "grafana_session_expiry"

BROWSER_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "brave-browser",
    "microsoft-edge",
]


def log(msg):
    """Diagnostics go to stderr; stdout carries only the MCP protocol."""
    print("grafana-mcp: " + msg, file=sys.stderr, flush=True)


class GrafanaError(Exception):
    pass


class AuthError(GrafanaError):
    pass


# --------------------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------------------


def http_request(method, path, cookie=None, body=None, timeout=60):
    """Return (status, headers, raw_body). Never raises on HTTP status codes."""
    if not GRAFANA_URL:
        raise GrafanaError("GRAFANA_URL is not set; pass it with `claude mcp add ... -e GRAFANA_URL=...`")
    headers = {"Accept": "application/json", "User-Agent": "grafana-mcp/" + VERSION}
    if cookie:
        headers["Cookie"] = COOKIE_NAME + "=" + cookie
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(GRAFANA_URL + path, data=data, headers=headers, method=method)
    try:
        resp = urllib.request.urlopen(req, timeout=timeout)
        return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()
    except urllib.error.URLError as e:
        raise GrafanaError("cannot reach %s: %s" % (GRAFANA_URL, e.reason))


def parse_set_cookies(headers):
    """Extract (session, expiry) from Set-Cookie headers; either may be None."""
    session, expiry = None, None
    for raw in headers.get_all("Set-Cookie") or []:
        first = raw.split(";", 1)[0].strip()
        if "=" not in first:
            continue
        name, value = first.split("=", 1)
        if name == COOKIE_NAME and value:
            session = value
        elif name == EXPIRY_COOKIE_NAME and value.isdigit():
            expiry = int(value)
    return session, expiry


# --------------------------------------------------------------------------------------
# Session: storage, rotation, login
# --------------------------------------------------------------------------------------


class Session:
    """Grafana login shared through SESSION_FILE by every process that uses this Grafana.

    Several processes can use the same login at once: one server per open Claude session,
    plus the CLI. Rotating the cookie invalidates the previous one, so they coordinate:
    each re-reads the file before using or rotating the cookie, and rotation and login
    happen under an exclusive file lock. A rotation by one process is then picked up by
    the others instead of logging them out.
    """

    def __init__(self):
        self.lock = threading.RLock()
        self._lock_depth = 0
        self.cookie = None
        self.expiry = 0
        self._load()

    def _load(self):
        try:
            with open(SESSION_FILE) as f:
                data = json.load(f)
        except OSError:
            self.cookie, self.expiry = None, 0  # no file: not logged in (or logged out elsewhere)
            return
        except ValueError:
            return
        self.cookie = data.get("cookie") or None
        self.expiry = int(data.get("expiry") or 0)

    def _ensure_dirs(self):
        for d in (STATE_DIR, os.path.dirname(SESSION_FILE)):
            os.makedirs(d, mode=0o700, exist_ok=True)
            os.chmod(d, 0o700)

    def _save(self):
        self._ensure_dirs()
        tmp = "%s.%d.tmp" % (SESSION_FILE, os.getpid())
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"cookie": self.cookie, "expiry": self.expiry}, f)
        os.replace(tmp, SESSION_FILE)

    @contextlib.contextmanager
    def _shared_lock(self):
        """Re-entrant: thread lock plus an exclusive flock on the session's lock file."""
        with self.lock:
            if self._lock_depth:
                self._lock_depth += 1
                try:
                    yield
                finally:
                    self._lock_depth -= 1
                return
            self._ensure_dirs()
            fd = os.open(SESSION_FILE + ".lock", os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                self._lock_depth = 1
                try:
                    yield
                finally:
                    self._lock_depth = 0
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def forget(self):
        with self._shared_lock():
            self.cookie, self.expiry = None, 0
            try:
                os.remove(SESSION_FILE)
            except OSError:
                pass

    def rotate(self, failed_cookie=None):
        """Make sure the shared session is fresh, rotating it like the web UI does.

        Returns False if the session is dead. If another process already rotated it (the
        cookie on disk differs from `failed_cookie`, or its expiry is still well ahead), that
        result is reused instead of rotating again.
        """
        with self._shared_lock():
            self._load()
            if not self.cookie:
                return False
            if failed_cookie is not None:
                if self.cookie != failed_cookie:
                    return True
            elif self.expiry - time.time() > 90:
                return True
            status, headers, _ = http_request("POST", "/api/user/auth-tokens/rotate", cookie=self.cookie)
            if status != 200:
                return False
            new_cookie, expiry = parse_set_cookies(headers)
            if new_cookie:
                self.cookie = new_cookie
            if expiry:
                self.expiry = expiry
            else:
                # 200 without a new cookie: the token was rotated moments ago and is still fresh.
                self.expiry = max(self.expiry, int(time.time()) + 120)
            self._save()
            return True

    def login(self):
        with self._shared_lock():
            # Another process may have logged in while this one waited for the lock.
            self._load()
            if self.cookie and http_request("GET", "/api/user", cookie=self.cookie)[0] == 200:
                return
            log("opening a browser window for Grafana login")
            self.cookie = browser_login()
            self.expiry = 0
            self._save()
            # Rotate right away: learns the expiry and detaches this session from the browser's copy.
            self.rotate()

    def request(self, method, path, body=None, interactive=True):
        """Authenticated request; rotates on expiry or 401 and, if interactive, logs in again."""
        with self.lock:
            self._load()  # pick up rotations and logins done by other processes
            if not self.cookie:
                if not interactive:
                    raise AuthError("not logged in; run: grafana_mcp.py login")
                self.login()
            elif self.expiry and self.expiry - time.time() < 60:
                self.rotate()
            cookie = self.cookie
        status, _, raw = http_request(method, path, cookie=cookie, body=body)
        if status == 401:
            if not self.rotate(failed_cookie=cookie):
                if not interactive:
                    raise AuthError("session expired; run: grafana_mcp.py login")
                self.login()
            status, _, raw = http_request(method, path, cookie=self.cookie, body=body)
        return status, raw

    def keepalive_forever(self):
        """Background thread: rotate before expiry. Never opens a browser."""
        while True:
            time.sleep(30)
            try:
                with self.lock:
                    self._load()
                    if self.cookie and self.expiry and self.expiry - time.time() < 90:
                        if not self.rotate():
                            log("session could not be rotated; it will log in again on next use")
            except Exception as e:  # keep the thread alive no matter what
                log("keepalive error: %s" % e)


# --------------------------------------------------------------------------------------
# Browser login via the Chrome DevTools protocol
# --------------------------------------------------------------------------------------


class DevTools:
    """Minimal WebSocket client for the Chrome DevTools protocol (text frames only)."""

    def __init__(self, ws_url, timeout=15):
        u = urllib.parse.urlparse(ws_url)
        self.sock = socket.create_connection((u.hostname, u.port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        handshake = (
            "GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            "Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n" % (u.path, u.hostname, u.port, key)
        )
        self.sock.sendall(handshake.encode())
        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise AuthError("DevTools handshake failed")
            resp += chunk
        head, self.buf = resp.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            raise AuthError("DevTools handshake refused: %r" % head.split(b"\r\n", 1)[0])
        self.next_id = 0

    def _send_frame(self, opcode, payload):
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise AuthError("browser closed the DevTools connection")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _recv_message(self):
        parts = []
        while True:
            b1, b2 = self._read(2)
            fin, opcode = b1 & 0x80, b1 & 0x0F
            n = b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x8:
                raise AuthError("browser closed the DevTools connection")
            if opcode == 0x9:
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:
                continue
            parts.append(data)
            if fin:
                return b"".join(parts).decode("utf-8", "replace")

    def call(self, method, params=None):
        self.next_id += 1
        msg_id = self.next_id
        self._send_frame(0x1, json.dumps({"id": msg_id, "method": method, "params": params or {}}).encode())
        while True:
            msg = json.loads(self._recv_message())
            if msg.get("id") == msg_id:
                if "error" in msg:
                    raise AuthError("DevTools %s failed: %s" % (method, msg["error"].get("message")))
                return msg.get("result", {})

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


def find_browser():
    override = os.environ.get("GRAFANA_MCP_BROWSER")
    for candidate in [override] if override else BROWSER_CANDIDATES:
        if os.path.isabs(candidate):
            if os.access(candidate, os.X_OK):
                return candidate
        else:
            found = shutil.which(candidate)
            if found:
                return found
    raise AuthError("no Chromium-based browser found; set GRAFANA_MCP_BROWSER to its executable")


def devtools_ws_url(port_file):
    """WebSocket URL of a running browser for this profile, or None."""
    try:
        with open(port_file) as f:
            port = int(f.readline().strip())
        with urllib.request.urlopen("http://127.0.0.1:%d/json/version" % port, timeout=2) as resp:
            return json.load(resp)["webSocketDebuggerUrl"]
    except (OSError, ValueError, KeyError):
        return None


def cookie_domain_matches(domain, host):
    d = (domain or "").lstrip(".").lower()
    return bool(d) and (host == d or host.endswith("." + d))


def page_targets(devtools):
    return [t for t in devtools.call("Target.getTargets").get("targetInfos", []) if t.get("type") == "page"]


def close_login_pages(devtools, host):
    """Close this Grafana's tabs; quit the browser only if no other login (another Grafana) is open."""
    try:
        for t in page_targets(devtools):
            if (urllib.parse.urlparse(t.get("url", "")).hostname or "") == host:
                devtools.call("Target.closeTarget", {"targetId": t["targetId"]})
        if not page_targets(devtools):
            devtools.call("Browser.close")
    except AuthError:
        pass  # closing the browser drops the connection; that's expected


def browser_login():
    """Open a dedicated browser window, wait for the user to log in, return the session cookie."""
    host = urllib.parse.urlparse(GRAFANA_URL).hostname or ""
    login_url = GRAFANA_URL + "/login"
    os.makedirs(PROFILE_DIR, mode=0o700, exist_ok=True)
    port_file = os.path.join(PROFILE_DIR, "DevToolsActivePort")

    ws_url = devtools_ws_url(port_file)
    reuse = ws_url is not None
    if not reuse:
        try:
            os.remove(port_file)
        except OSError:
            pass
        subprocess.Popen(
            [
                find_browser(),
                "--user-data-dir=" + PROFILE_DIR,
                "--remote-debugging-port=0",
                "--no-first-run",
                "--no-default-browser-check",
                "--new-window",
                login_url,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        deadline = time.time() + 30
        while ws_url is None and time.time() < deadline:
            time.sleep(0.5)
            ws_url = devtools_ws_url(port_file)
        if ws_url is None:
            raise AuthError("the browser did not start its DevTools endpoint within 30s")

    devtools = DevTools(ws_url)
    found = None
    try:
        if reuse:
            devtools.call("Target.createTarget", {"url": login_url, "newWindow": True})
        deadline = time.time() + LOGIN_TIMEOUT
        rejected = set()
        while found is None and time.time() < deadline:
            for c in devtools.call("Storage.getCookies").get("cookies", []):
                value = c.get("value")
                if c.get("name") != COOKIE_NAME or not cookie_domain_matches(c.get("domain"), host):
                    continue
                if not value or value in rejected:
                    continue
                status, _, _ = http_request("GET", "/api/user", cookie=value)
                if status == 200:
                    found = value
                    break
                rejected.add(value)  # stale cookie left in the profile from an older session
            if found is None:
                time.sleep(2)
        if found is None:
            raise AuthError("no Grafana login within %ds" % LOGIN_TIMEOUT)
        close_login_pages(devtools, host)
    finally:
        devtools.close()
    log("login captured")
    return found


# --------------------------------------------------------------------------------------
# Time helpers
# --------------------------------------------------------------------------------------

_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
_RELATIVE = re.compile(r"^now(?:\s*-\s*(\d+)\s*([smhdw]))?$")
_DURATION = re.compile(r"^(\d+(?:\.\d+)?)\s*([smhdw]?)$")


def parse_time(value, default=None, now=None):
    """Unix seconds (or ms), RFC 3339, 'now' or 'now-<n><s|m|h|d|w>' -> unix seconds (float)."""
    if value is None or value == "":
        value = default
    if value is None:
        raise ValueError("time value required")
    now = time.time() if now is None else now
    if isinstance(value, (int, float)):
        v = float(value)
        return v / 1000.0 if v > 1e12 else v
    s = str(value).strip()
    m = _RELATIVE.match(s)
    if m:
        return now - (int(m.group(1)) * _UNITS[m.group(2)] if m.group(1) else 0)
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return parse_time(float(s), now=now)
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("unrecognised time %r (use unix seconds, RFC 3339, or now-1h)" % value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def parse_duration(value, default=60):
    """'30s', '5m', '1h' or plain seconds -> seconds (float)."""
    if value is None or value == "":
        return float(default)
    if isinstance(value, (int, float)):
        return float(value)
    m = _DURATION.match(str(value).strip())
    if not m:
        raise ValueError("unrecognised duration %r (use 30s, 5m, 1h)" % value)
    return float(m.group(1)) * _UNITS[m.group(2) or "s"]


def fmt_ts(t):
    return datetime.fromtimestamp(float(t), timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


# --------------------------------------------------------------------------------------
# Output formatting
# --------------------------------------------------------------------------------------


def truncate(text):
    if len(text) <= MAX_OUTPUT:
        return text
    return text[:MAX_OUTPUT] + "\n... truncated (%d more characters); narrow the query" % (len(text) - MAX_OUTPUT)


def fmt_labels(labels):
    name = labels.get("__name__", "")
    rest = ",".join('%s="%s"' % (k, v) for k, v in sorted(labels.items()) if k != "__name__")
    return name + "{" + rest + "}"


def split_common_labels(series):
    """Labels shared by every series are printed once instead of on every line."""
    if len(series) < 2:
        return {}, [s.get("metric", {}) for s in series]
    common = dict(series[0].get("metric", {}))
    for s in series[1:]:
        m = s.get("metric", {})
        common = {k: v for k, v in common.items() if m.get(k) == v}
    return common, [{k: v for k, v in s.get("metric", {}).items() if k not in common} for s in series]


def format_prometheus(payload, changes_only=False):
    if payload.get("status") != "success":
        return "query failed: %s: %s" % (payload.get("errorType", "?"), payload.get("error", payload))
    data = payload.get("data", {})
    rtype, result = data.get("resultType"), data.get("result", [])
    if rtype in ("scalar", "string"):
        return "%s: %s @ %s UTC" % (rtype, result[1], fmt_ts(result[0]))
    if not result:
        return "no data"
    common, labels = split_common_labels(result)
    lines = ["%d series (%s)" % (len(result), rtype)]
    if common:
        lines.append("common labels: " + fmt_labels(common))
    for s, lab in zip(result, labels):
        if rtype == "vector":
            t, v = s["value"]
            lines.append("%s = %s @ %s UTC" % (fmt_labels(lab), v, fmt_ts(t)))
        else:
            points, prev = [], None
            for t, v in s.get("values", []):
                if changes_only and v == prev:
                    continue
                points.append("%s=%s" % (fmt_ts(t)[5:], v))
                prev = v
            lines.append("%s (%d points%s)" % (fmt_labels(lab), len(s.get("values", [])), ", changes only" if changes_only else ""))
            lines.append("  " + "  ".join(points))
    if any(warning for warning in payload.get("warnings", [])):
        lines.append("warnings: " + "; ".join(payload["warnings"]))
    return "\n".join(lines)


_LOG_SKIP_FIELDS = {"sort", "id", "file", "ingest_timestamp"}


def format_log_frames(result, fields=None):
    if result.get("error"):
        return "query failed: " + str(result["error"])
    rows = []
    for frame in result.get("frames", []):
        schema = frame.get("schema", {}).get("fields", [])
        names = [f.get("name") for f in schema]
        time_fields = {f.get("name") for f in schema if f.get("type") == "time"}
        values = frame.get("data", {}).get("values", [])
        if not values:
            continue
        for i in range(len(values[0])):
            row = {n: (col[i] if i < len(col) else None) for n, col in zip(names, values)}
            rows.append((row, time_fields))
    if not rows:
        return "no log lines"

    def ts_of(item):
        row, time_fields = item
        for n in time_fields:
            if isinstance(row.get(n), (int, float)):
                return row[n]
        return 0

    rows.sort(key=ts_of)
    lines = ["%d log lines (oldest first)" % len(rows)]
    for row, time_fields in rows:
        t = ts_of((row, time_fields))
        stamp = fmt_ts(t / 1000.0) if t else "?"
        keys = fields or [k for k in row if k not in _LOG_SKIP_FIELDS and k not in time_fields and k != "message"]
        parts = ["%s=%s" % (k, str(row.get(k))[:200]) for k in keys if row.get(k) not in (None, "")]
        message = "" if fields else str(row.get("message") or "")
        line = stamp + " | " + " ".join(parts)
        if message:
            line += " | " + message.replace("\n", " ")[:1000]
        lines.append(line)
    return "\n".join(lines)


# --------------------------------------------------------------------------------------
# Tools
# --------------------------------------------------------------------------------------

SESSION = None  # created lazily so `logout` and tests never touch the network


def session():
    global SESSION
    if SESSION is None:
        SESSION = Session()
        threading.Thread(target=SESSION.keepalive_forever, daemon=True).start()
    return SESSION


def api_json(method, path, body=None):
    status, raw = session().request(method, path, body=body)
    text = raw.decode("utf-8", "replace")
    if status >= 400:
        raise GrafanaError("HTTP %d from %s: %s" % (status, path.split("?", 1)[0], text[:2000]))
    try:
        return json.loads(text)
    except ValueError:
        raise GrafanaError("non-JSON response from %s: %s" % (path.split("?", 1)[0], text[:500]))


def proxy_path(uid, api_path, params):
    return "/api/datasources/proxy/uid/%s%s?%s" % (
        urllib.parse.quote(str(uid), safe=""),
        api_path,
        urllib.parse.urlencode(params),
    )


def tool_login(args):
    session().login()
    user = api_json("GET", "/api/user")
    return "Logged in to %s as %s." % (GRAFANA_URL, user.get("login") or user.get("email") or "?")


def tool_list_datasources(args):
    items = api_json("GET", "/api/datasources")
    pattern = args.get("filter")
    rx = re.compile(pattern, re.I) if pattern else None
    rows = [
        "%s  %s  %s" % (d.get("uid"), d.get("type"), d.get("name"))
        for d in items
        if not rx or rx.search(d.get("name", "")) or rx.search(d.get("type", ""))
    ]
    return "uid  type  name\n" + "\n".join(rows) if rows else "no matching datasources"


def tool_prometheus_query(args):
    params = {"query": args["query"]}
    if args.get("time"):
        params["time"] = "%.3f" % parse_time(args["time"])
    payload = api_json("GET", proxy_path(args["datasource_uid"], "/api/v1/query", params))
    return format_prometheus(payload)


def tool_prometheus_query_range(args):
    end = parse_time(args.get("end"), default="now")
    start = parse_time(args.get("start"), default="now-1h")
    step = parse_duration(args.get("step"), default=max(15, int((end - start) / 120)))
    params = {"query": args["query"], "start": "%.3f" % start, "end": "%.3f" % end, "step": "%g" % step}
    payload = api_json("GET", proxy_path(args["datasource_uid"], "/api/v1/query_range", params))
    return format_prometheus(payload, changes_only=bool(args.get("changes_only")))


def tool_logs_search(args):
    end = parse_time(args.get("to"), default="now")
    start = parse_time(args.get("from"), default="now-1h")
    limit = max(1, min(int(args.get("limit") or 100), 5000))
    body = {
        "from": str(int(start * 1000)),
        "to": str(int(end * 1000)),
        "queries": [
            {
                "refId": "A",
                "datasource": {"uid": args["datasource_uid"]},
                "query": args.get("query") or "*",
                "metrics": [{"type": "logs", "id": "1", "settings": {"limit": str(limit)}}],
                "bucketAggs": [],
            }
        ],
    }
    result = api_json("POST", "/api/ds/query", body).get("results", {}).get("A", {})
    return format_log_frames(result, fields=args.get("fields"))


def tool_api_get(args):
    path = args["path"]
    if not path.startswith("/api/"):
        raise GrafanaError("path must start with /api/")
    params = args.get("params") or {}
    if params:
        path += ("&" if "?" in path else "?") + urllib.parse.urlencode(params, doseq=True)
    status, raw = session().request("GET", path)
    text = raw.decode("utf-8", "replace")
    if status >= 400:
        raise GrafanaError("HTTP %d: %s" % (status, text[:2000]))
    try:
        text = json.dumps(json.loads(text), separators=(",", ":"))
    except ValueError:
        pass
    return text


TIME_HELP = "Unix seconds, RFC 3339 (e.g. 2026-01-02T15:04:05Z), or relative like now-1h / now-30m. All output times are UTC."

TOOLS = [
    {
        "name": "grafana_login",
        "description": "Open a browser window to (re)log in to Grafana. Only needed if other tools report an auth problem; they log in automatically on first use.",
        "inputSchema": {"type": "object", "properties": {}},
        "handler": tool_login,
    },
    {
        "name": "list_datasources",
        "description": "List Grafana datasources (uid, type, name). Use it to find the datasource_uid for the other tools.",
        "inputSchema": {
            "type": "object",
            "properties": {"filter": {"type": "string", "description": "Case-insensitive regex matched against name or type."}},
        },
        "handler": tool_list_datasources,
    },
    {
        "name": "prometheus_query",
        "description": "Instant PromQL/MetricsQL query against a Prometheus-compatible datasource (Prometheus, VictoriaMetrics, Mimir).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "datasource_uid": {"type": "string"},
                "query": {"type": "string"},
                "time": {"type": "string", "description": "Evaluation time; default now. " + TIME_HELP},
            },
            "required": ["datasource_uid", "query"],
        },
        "handler": tool_prometheus_query,
    },
    {
        "name": "prometheus_query_range",
        "description": "Range PromQL/MetricsQL query. Labels shared by all series are printed once. Use changes_only to print a point only when its value changes (good for readiness, roles and counters).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "datasource_uid": {"type": "string"},
                "query": {"type": "string"},
                "start": {"type": "string", "description": "Default now-1h. " + TIME_HELP},
                "end": {"type": "string", "description": "Default now. " + TIME_HELP},
                "step": {"type": "string", "description": "e.g. 30s, 5m; default about 120 points."},
                "changes_only": {"type": "boolean"},
            },
            "required": ["datasource_uid", "query"],
        },
        "handler": tool_prometheus_query_range,
    },
    {
        "name": "logs_search",
        "description": "Search logs in a Quickwit or Elasticsearch datasource (Lucene-style query, e.g. `container_name:worker AND error`). Returns lines oldest first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "datasource_uid": {"type": "string"},
                "query": {"type": "string", "description": "Default * (everything)."},
                "from": {"type": "string", "description": "Default now-1h. " + TIME_HELP},
                "to": {"type": "string", "description": "Default now. " + TIME_HELP},
                "limit": {"type": "integer", "description": "Max lines, default 100, max 5000."},
                "fields": {"type": "array", "items": {"type": "string"}, "description": "Only print these fields (default: all useful fields plus message)."},
            },
            "required": ["datasource_uid"],
        },
        "handler": tool_logs_search,
    },
    {
        "name": "grafana_api_get",
        "description": "Read-only GET of any Grafana HTTP API path (must start with /api/), e.g. /api/search, /api/dashboards/uid/<uid>, /api/v1/provisioning/alert-rules. Response JSON is compacted.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "params": {"type": "object", "description": "Query string parameters."},
            },
            "required": ["path"],
        },
        "handler": tool_api_get,
    },
]

HANDLERS = {t["name"]: t["handler"] for t in TOOLS}
TOOL_LIST = [{k: v for k, v in t.items() if k != "handler"} for t in TOOLS]

INSTRUCTIONS = (
    "Read-only access to Grafana with the user's own login. Call list_datasources first to find "
    "datasource UIDs. Times accept unix seconds, RFC 3339 or now-1h; all output is UTC. If a tool "
    "opens a login window, the user must finish logging in in the browser."
)

# --------------------------------------------------------------------------------------
# MCP (JSON-RPC 2.0 over stdio, newline-delimited)
# --------------------------------------------------------------------------------------


def handle_message(msg):
    """Return a response dict, or None for notifications."""
    msg_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}

    def result(value):
        return {"jsonrpc": "2.0", "id": msg_id, "result": value}

    def error(code, message):
        return {"jsonrpc": "2.0", "id": msg_id, "error": {"code": code, "message": message}}

    if method == "initialize":
        return result(
            {
                "protocolVersion": params.get("protocolVersion") or "2025-06-18",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "grafana-mcp", "version": VERSION},
                "instructions": INSTRUCTIONS,
            }
        )
    if msg_id is None:
        return None  # notifications such as notifications/initialized
    if method == "ping":
        return result({})
    if method == "tools/list":
        return result({"tools": TOOL_LIST})
    if method == "tools/call":
        name = params.get("name")
        handler = HANDLERS.get(name)
        if handler is None:
            return error(-32602, "unknown tool: %s" % name)
        try:
            text = handler(params.get("arguments") or {})
            return result({"content": [{"type": "text", "text": truncate(text)}]})
        except (GrafanaError, ValueError, KeyError) as e:
            detail = ("missing argument %s" % e) if isinstance(e, KeyError) else str(e)
            return result({"content": [{"type": "text", "text": "Error: " + detail}], "isError": True})
        except Exception as e:
            log("tool %s crashed: %r" % (name, e))
            return result({"content": [{"type": "text", "text": "Error: %r" % e}], "isError": True})
    return error(-32601, "method not found: %s" % method)


def serve():
    write_lock = threading.Lock()

    def send(obj):
        with write_lock:
            sys.stdout.write(json.dumps(obj) + "\n")
            sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}})
            continue
        batch = msg if isinstance(msg, list) else [msg]
        for m in batch:
            response = handle_message(m)
            if response is not None:
                send(response)


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "serve"
    if cmd == "serve":
        serve()
    elif cmd == "login":
        print(tool_login({}))
    elif cmd == "status":
        s = Session()
        if not s.cookie:
            print("not logged in")
            return 1
        status, raw = s.request("GET", "/api/user", interactive=False)
        if status != 200:
            print("session invalid (HTTP %d); run: grafana_mcp.py login" % status)
            return 1
        user = json.loads(raw)
        print("logged in to %s as %s; session rotates before %s UTC" % (GRAFANA_URL, user.get("login"), fmt_ts(s.expiry)))
    elif cmd == "logout":
        Session().forget()
        print("session forgotten (%s removed)" % SESSION_FILE)
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except GrafanaError as e:
        print("Error: %s" % e, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        sys.exit(130)
