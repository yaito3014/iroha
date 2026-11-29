"""Per-user stream keys for live/: MediaMTX's auth hook plus the panel's key API.

Each member of the Authentik "streamers" group gets one stream key. OBS sends
it as `<any name>?pass=<key>`; the key alone identifies the streamer, and the
stream name is free. Users are known by their Authentik uid, which a rename
does not change; usernames are only shown. Two listeners keep the halves apart:

- :8000 /auth is MediaMTX's HTTP auth hook (authMethod: http). Only MediaMTX
  calls it; Caddy has no route to it.
- :8001 serves the panel, reached only through Caddy's forward auth, which
  sets X-Authentik-Uid (and strips any client-sent copy): /keys/me is the
  caller's key, and /api/v3/... is a filtered view of MediaMTX's API. The
  filter passes only the lists the panel reads, blanks every connection's
  query (where RTMP carries the key), names the streamer behind each
  connection, and lets a streamer kick only their own streams and their
  viewers.

Stdlib only, so it runs on the stock python image without a build step.
"""

import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Mapping
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple, Protocol

log = logging.getLogger("keys")

# Same networks the internal-auth config allowed for the API.
API_NETWORKS = tuple(
    ipaddress.ip_network(n) for n in ("127.0.0.1/32", "::1/128", "172.16.0.0/12")
)

# MediaMTX auth "protocol" -> its API's connection lists, for kicking. RTMPS
# publishes also report "rtmp", so a connection is looked for in both lists.
KICK_ENDPOINTS = {
    "rtmp": ("rtmpconns", "rtmpsconns"),
    "rtsp": ("rtspsessions",),
    "webrtc": ("webrtcsessions",),
    "srt": ("srtconns",),
}

# The API lists the panel reads; everything else in MediaMTX's API is hidden.
LIST_ENDPOINTS = frozenset(
    {
        "/v3/paths/list",
        "/v3/rtmpconns/list",
        "/v3/rtmpsconns/list",
        "/v3/rtspsessions/list",
        "/v3/webrtcsessions/list",
    }
)
# Connection lists the panel may kick from (srt is off in mediamtx.yml).
KICKABLE = frozenset({"rtmpconns", "rtmpsconns", "rtspsessions", "webrtcsessions"})

MAX_BODY = 64 * 1024
# How often ended connections are dropped from the record (seconds).
PRUNE_INTERVAL = 60


def _field(req: Mapping[str, object], key: str) -> str:
    value = req.get(key)
    return value if isinstance(value, str) else ""


def _replace_json(path: Path, data: object, *, durable: bool) -> None:
    """Atomically replace `path` with `data` as JSON, readable by its owner."""
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        os.fchmod(f.fileno(), 0o600)
        json.dump(data, f)
        if durable:
            f.flush()
            os.fsync(f.fileno())
    os.replace(tmp, path)


class KeyStore:
    """{uid: key} in a JSON file, readable by its owner only.

    Keys are stored as-is so the panel can show them again.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._keys = self._load()

    def _load(self) -> dict[str, str]:
        try:
            data = json.loads(self._path.read_text())
        except FileNotFoundError:
            return {}
        if not isinstance(data, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in data.items()
        ):
            raise ValueError(f"{self._path}: expected a {{user: key}} object")
        return dict(data)

    def _save(self) -> None:
        _replace_json(self._path, self._keys, durable=True)

    def get(self, user: str) -> str | None:
        with self._lock:
            return self._keys.get(user)

    def owner(self, key: str) -> str | None:
        if not key:
            return None
        with self._lock:
            items = list(self._keys.items())
        found = None
        # Compare against every key without stopping early, so timing does not
        # reveal how much of a guess matched.
        for user, candidate in items:
            if hmac.compare_digest(candidate.encode(), key.encode()):
                found = user
        return found

    def reset(self, user: str) -> str:
        key = secrets.token_urlsafe(32)
        with self._lock:
            self._keys[user] = key
            self._save()
        return key


class GroupMembers:
    """Cached "is this user in the group" and "what is their username", over a
    fetch of the member list ({uid: username}).

    If a refresh fails, the last good list stays in use until it is max_stale
    old, so a short Authentik outage does not stop streams from starting.
    """

    def __init__(
        self,
        fetch: Callable[[], Mapping[str, str]],
        ttl: float = 60,
        max_stale: float = 3600,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._fetch = fetch
        self._ttl = ttl
        self._max_stale = max_stale
        self._clock = clock
        self._lock = threading.Lock()
        # Replaced on each fetch, never changed in place.
        self._members: Mapping[str, str] = {}
        self._fetched_at: float | None = None

    def _current(self) -> Mapping[str, str]:
        now = self._clock()
        with self._lock:
            if self._fetched_at is None or now - self._fetched_at >= self._ttl:
                try:
                    self._members = dict(self._fetch())
                    self._fetched_at = now
                except (OSError, ValueError) as e:
                    log.warning("group lookup failed: %s", e)
                    if (
                        self._fetched_at is None
                        or now - self._fetched_at >= self._max_stale
                    ):
                        return {}
            return self._members

    def __call__(self, user: str) -> bool:
        return user in self._current()

    def names(self) -> Mapping[str, str]:
        """All members, {uid: username}. While Authentik is down, every call
        past the ttl retries it, so callers take this once per request."""
        return self._current()


def authentik_group_fetcher(
    base_url: str, group: str, token: str, timeout: float = 10
) -> Callable[[], dict[str, str]]:
    """Active members of one Authentik group ({uid: username}), via a token
    that may view it."""
    query = urllib.parse.urlencode({"name": group, "include_users": "true"})
    url = f"{base_url}/api/v3/core/groups/?{query}"

    def fetch() -> dict[str, str]:
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as res:
                data = json.load(res)
        except urllib.error.HTTPError as e:
            e.close()
            raise OSError(f"HTTP {e.code} from {url}") from None
        return {
            u["uid"]: u["username"]
            for g in data.get("results", [])
            if g.get("name") == group
            for u in g.get("users_obj") or []
            if u.get("is_active")
        }

    return fetch


class UpstreamError(Exception):
    """A MediaMTX API call failed; status is its HTTP status (502: unreachable)."""

    def __init__(self, status: int) -> None:
        super().__init__(f"MediaMTX API: HTTP {status}")
        self.status = status


class MediaMTX(Protocol):
    def get(self, path: str) -> object: ...
    def post(self, path: str) -> None: ...


class MediaMTXClient:
    def __init__(self, base_url: str, timeout: float = 5) -> None:
        self._base = base_url
        self._timeout = timeout

    def _call(self, method: str, path: str) -> bytes:
        data = b"" if method == "POST" else None
        req = urllib.request.Request(self._base + path, data=data, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self._timeout) as res:
                return bytes(res.read())
        except urllib.error.HTTPError as e:
            e.close()
            raise UpstreamError(e.code) from None
        except OSError as e:
            log.warning("MediaMTX API %s %s: %s", method, path, e)
            raise UpstreamError(502) from None

    def get(self, path: str) -> object:
        try:
            return json.loads(self._call("GET", path))
        except ValueError:
            raise UpstreamError(502) from None

    def post(self, path: str) -> None:
        self._call("POST", path)


class Members(Protocol):
    def __call__(self, user: str) -> bool: ...
    def names(self) -> Mapping[str, str]: ...


class _Conn(NamedTuple):
    user: str
    name: str  # the username when it was published, shown if it is gone
    protocol: str


class App:
    def __init__(
        self,
        store: KeyStore,
        members: Members,
        admins: Members,
        api: MediaMTX,
        conns_file: Path,
    ) -> None:
        self.store = store
        self.members = members  # may stream and use the panel
        self.admins = admins  # may also kick anyone's streams and viewers
        self.api = api
        self._lock = threading.Lock()
        # Connection id -> who published on it, saved to conns_file so a
        # restart of this service keeps it while MediaMTX keeps the streams.
        # prune() drops the connections that ended.
        self._conns_file = conns_file
        self._conns = self._load_conns()

    def _load_conns(self) -> dict[str, _Conn]:
        try:
            data = json.loads(self._conns_file.read_text())
            return {
                str(cid): _Conn(*(str(v) for v in conn))
                for cid, conn in data.items()
                if isinstance(conn, list) and len(conn) == len(_Conn._fields)
            }
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, AttributeError, TypeError) as e:
            log.warning("ignoring %s: %s", self._conns_file, e)
            return {}

    def _save_conns(self) -> None:
        """Write the record; call with the lock held."""
        try:
            # Not fsynced: it only has to outlive this process, not the host
            # (MediaMTX's connections do not survive a host crash either).
            _replace_json(
                self._conns_file,
                {cid: list(conn) for cid, conn in self._conns.items()},
                durable=False,
            )
        except OSError as e:
            log.warning("cannot save %s: %s", self._conns_file, e)

    def authorize(self, req: Mapping[str, object]) -> bool:
        """Decide one MediaMTX auth request (its JSON body, decoded)."""
        action = _field(req, "action")
        user = name = None
        if action == "publish":
            # The query's user= is ignored: the key alone says who this is. RTMP
            # and RTSP send it as the password, WHIP as a Bearer token.
            key = _field(req, "password") or _field(req, "token")
            user = self.store.owner(key)
            name = None if user is None else self.members.names().get(user)
            ok = (
                user is not None
                and name is not None
                and self._remember(
                    key, _field(req, "id"), _Conn(user, name, _field(req, "protocol"))
                )
            )
        elif action == "api":
            ok = _api_ip_allowed(_field(req, "ip"))
        else:
            ok = False
        # Never log the key.
        log.info(
            "%s %s path=%r user=%r uid=%s ip=%s protocol=%s",
            "allow" if ok else "deny",
            action,
            _field(req, "path"),
            name,
            user,
            _field(req, "ip"),
            _field(req, "protocol"),
        )
        return ok

    def _remember(self, key: str, conn_id: str, conn: _Conn) -> bool:
        """Record a publish, unless its key was reset since it was checked."""
        # Under the lock reset_key holds while it replaces the key and takes
        # the connections to kick: either this one is among them, or the
        # key no longer matches here. The membership check before it is slow
        # (Authentik), so it stays outside.
        with self._lock:
            if self.store.owner(key) != conn.user:
                return False
            self._conns[conn_id] = conn
            self._save_conns()
        return True

    def owner_of(self, conn_id: str) -> str | None:
        with self._lock:
            conn = self._conns.get(conn_id)
        return conn.user if conn else None

    def _shown_owner(self, conn_id: str, names: Mapping[str, str]) -> str:
        """The username to show for a connection's publisher, or ""."""
        with self._lock:
            conn = self._conns.get(conn_id)
        if conn is None:
            return ""
        return names.get(conn.user) or conn.name

    def _kick(self, protocol: str, conn_id: str) -> None:
        endpoints = KICK_ENDPOINTS.get(protocol)
        if endpoints is None:
            log.warning("cannot kick %s connection %s", protocol, conn_id)
            return
        for endpoint in endpoints:
            try:
                self.api.post(f"/v3/{endpoint}/kick/{conn_id}")
                return
            except UpstreamError as e:
                if e.status != 404:  # 404: not in this list, or already ended
                    log.warning("kick %s %s: %s", protocol, conn_id, e)
                    return

    def reset_key(self, user: str) -> str:
        """Issue a new key, then end the streams started with the old one."""
        with self._lock:
            key = self.store.reset(user)
            mine = [(cid, c) for cid, c in self._conns.items() if c.user == user]
            for cid, _ in mine:
                del self._conns[cid]
            self._save_conns()
        for cid, conn in mine:
            self._kick(conn.protocol, cid)
        log.info("reset key uid=%s, kicked %d session(s)", user, len(mine))
        return key

    def prune(self) -> None:
        """Drop the connections MediaMTX no longer has open."""
        with self._lock:
            before = set(self._conns)
        # Connections recorded from here on are kept: the lists may predate them.
        open_ids: set[str] = set()
        for endpoint in (e for es in KICK_ENDPOINTS.values() for e in es):
            path = f"/v3/{endpoint}/list"
            try:
                data = self.api.get(path)
            except UpstreamError as e:
                if e.status == 404:  # that server is off: nothing open there
                    continue
                log.warning("prune skipped: %s: %s", path, e)
                return
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, list):
                log.warning("prune skipped: %s: unexpected response", path)
                return
            open_ids.update(str(i.get("id")) for i in items if isinstance(i, dict))
        with self._lock:
            ended = (before - open_ids) & self._conns.keys()
            for cid in ended:
                del self._conns[cid]
            if ended:
                self._save_conns()

    def api_list(
        self, path: str, names: Mapping[str, str] | None = None
    ) -> tuple[int, object]:
        """One of the panel's MediaMTX lists, with keys removed. `names` is
        the streamers' member list if the caller already has it."""
        if path not in LIST_ENDPOINTS:
            return 404, None
        try:
            data = self.api.get(path)
        except UpstreamError as e:
            return (404 if e.status == 404 else 502), None
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return 502, None
        if names is None:
            names = self.members.names()
        for item in items:
            if not isinstance(item, dict):
                continue
            if "query" in item:
                item["query"] = ""
            # MediaMTX's own "user" is the client-sent user=, which anyone can
            # set; replace it with who the key belongs to.
            if "user" in item:
                item["user"] = self._shown_owner(str(item.get("id")), names)
        return 200, data

    def api_kick(self, user: str, kind: str, conn_id: str) -> int:
        """Kick a connection if it is the caller's stream or one of its viewers,
        or any connection if the caller is an admin."""
        if kind not in KICKABLE:
            return 404
        try:
            conn_id = str(uuid.UUID(conn_id))  # canonical form, as MediaMTX uses
        except ValueError:
            return 404
        try:
            if (
                self.owner_of(conn_id) != user
                and not self.admins(user)
                and not self._reads_from(user, kind, conn_id)
            ):
                return 403
            self.api.post(f"/v3/{kind}/kick/{conn_id}")
        except UpstreamError as e:
            return 404 if e.status == 404 else 502
        log.info("kick %s %s by uid=%s", kind, conn_id, user)
        return 200

    def _reads_from(self, user: str, kind: str, conn_id: str) -> bool:
        """Whether the connection is on a path `user` is publishing right now."""
        target = self.api.get(f"/v3/{kind}/get/{conn_id}")
        path = target.get("path") if isinstance(target, dict) else None
        if not isinstance(path, str) or not path:
            return False
        info = self.api.get("/v3/paths/get/" + urllib.parse.quote(path, safe="/"))
        source = info.get("source") if isinstance(info, dict) else None
        source_id = source.get("id") if isinstance(source, dict) else None
        return isinstance(source_id, str) and self.owner_of(source_id) == user


def _api_ip_allowed(ip: str) -> bool:
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in API_NETWORKS)


class _Handler(BaseHTTPRequestHandler):
    app: App

    def reply(self, status: int, body: object = None) -> None:
        data = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        if body is not None:
            self.send_header("Content-Type", "application/json")
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:
        self.reply(404)

    def do_POST(self) -> None:
        self.reply(404)

    def log_message(self, format: str, *args: object) -> None:
        pass  # decisions are logged by App instead


def make_auth_server(address: tuple[str, int], app: App) -> ThreadingHTTPServer:
    class AuthHandler(_Handler):
        def do_POST(self) -> None:
            if self.path != "/auth":
                self.reply(404)
                return
            length = int(self.headers.get("Content-Length") or 0)
            try:
                req = json.loads(self.rfile.read(min(length, MAX_BODY)))
            except ValueError:
                req = None
            if not isinstance(req, dict):
                self.reply(400)
                return
            self.reply(200 if app.authorize(req) else 401)

    return ThreadingHTTPServer(address, AuthHandler)


KICK_PATH = re.compile(r"/api/v3/([a-z]+)/kick/([^/]+)")


class _Caller(NamedTuple):
    uid: str
    names: Mapping[str, str]  # the streamers' member list, looked up once


def make_keys_server(address: tuple[str, int], app: App) -> ThreadingHTTPServer:
    def me(caller: _Caller, key: str | None) -> dict[str, object]:
        # "admin" only decides which kick buttons the panel shows; api_kick
        # checks it again.
        return {
            "user": caller.names[caller.uid],
            "key": key,
            "admin": app.admins(caller.uid),
        }

    class KeysHandler(_Handler):
        def caller(self) -> _Caller | None:
            """The caller, or None after replying with an error."""
            uid = (self.headers.get("X-Authentik-Uid") or "").strip()
            if not uid:
                self.reply(401)
                return None
            names = app.members.names()
            if uid not in names:
                self.reply(403)
                return None
            return _Caller(uid, names)

        def from_panel(self) -> bool:
            # A cross-site form cannot set this header without a CORS preflight,
            # so a foreign page cannot make the caller's browser change things.
            if self.headers.get("X-Requested-With") == "live-panel":
                return True
            self.reply(403)
            return False

        def do_GET(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            if path == "/keys/me":
                if caller := self.caller():
                    self.reply(200, me(caller, app.store.get(caller.uid)))
            elif path.startswith("/api/"):
                if caller := self.caller():
                    self.reply(*app.api_list(path.removeprefix("/api"), caller.names))
            else:
                self.reply(404)

        def do_POST(self) -> None:
            path = urllib.parse.urlsplit(self.path).path
            kick = KICK_PATH.fullmatch(path)
            if path == "/keys/me/reset":
                if (caller := self.caller()) and self.from_panel():
                    self.reply(200, me(caller, app.reset_key(caller.uid)))
            elif kick:
                if (caller := self.caller()) and self.from_panel():
                    self.reply(app.api_kick(caller.uid, kick[1], kick[2]))
            else:
                self.reply(404)

    return ThreadingHTTPServer(address, KeysHandler)


def _prune_forever(app: App) -> None:
    while True:
        time.sleep(PRUNE_INTERVAL)
        try:
            app.prune()
        except Exception:
            log.exception("prune failed")


def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    env = os.environ

    def group(name: str) -> GroupMembers:
        return GroupMembers(
            authentik_group_fetcher(
                env["AUTHENTIK_URL"].rstrip("/"), name, env["AUTHENTIK_TOKEN"]
            )
        )

    app = App(
        KeyStore(Path(env.get("KEYS_FILE", "/data/keys.json"))),
        group(env.get("AUTHENTIK_GROUP", "streamers")),
        group(env.get("AUTHENTIK_ADMIN_GROUP", "live-admins")),
        MediaMTXClient(env.get("MEDIAMTX_API", "http://mediamtx:9997")),
        Path(env.get("CONNS_FILE", "/data/conns.json")),
    )
    auth = make_auth_server(("0.0.0.0", 8000), app)
    keys = make_keys_server(("0.0.0.0", 8001), app)
    threading.Thread(target=auth.serve_forever, daemon=True).start()
    threading.Thread(target=_prune_forever, args=(app,), daemon=True).start()
    log.info("auth hook on :8000, panel API on :8001")
    keys.serve_forever()


if __name__ == "__main__":
    main()
