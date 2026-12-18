"""Private, bounded foundation HTTPS session. No persistence or automatic retries."""
import getpass
import http.client
import warnings
import http.cookiejar
import ipaddress
import io
import json
import time
import socket
import ssl
from urllib.request import Request
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from uuid import UUID

HOME = "https://wildstone.home.arpa"
AUTH = "https://auth.wildstone.home.arpa"
ORIGINS = frozenset((HOME, AUTH, "https://arcane.wildstone.home.arpa"))
MAX_BODY = 2 * 1024 * 1024


class SessionError(RuntimeError):
    """Redacted transport or authentication refusal; never automatically replay."""


def _trusted_context(ca_file):
    # Unlike create_default_context, this never reads SSLKEYLOGFILE from env.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cafile=str(ca_file))
    return context


def _prompt_password():
    # A controlling TTY is mandatory. GetPassWarning becomes an exception before
    # getpass's stdin/echo fallback can read any credential.
    with open("/dev/tty", "w", encoding="utf-8") as tty:
        if not tty.isatty():
            raise SessionError("Private controlling TTY required")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            return getpass.getpass("First Owner password: ", stream=tty)


class _TimedReader(io.RawIOBase):
    def __init__(self, owner, stream):
        self.owner, self.stream = owner, stream
        self.remaining = MAX_BODY + 65536

    def readable(self):
        return True

    def readinto(self, buffer):
        self.owner.arm()
        count = self.stream.readinto(buffer)
        self.remaining -= count or 0
        if self.remaining < 0:
            raise SessionError("HTTPS wire exceeds bound")
        return count

    def close(self):
        self.stream.close()
        super().close()


class _TimedSocket:
    """Keep socket-file refcount semantics while bounding each underlying read."""
    def __init__(self, raw, deadline):
        self.raw, self.deadline = raw, deadline

    def arm(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError()
        self.raw.settimeout(min(15, remaining))

    def sendall(self, data):
        self.arm()
        self.raw.sendall(data)

    def makefile(self, mode):
        return io.BufferedReader(_TimedReader(self, self.raw.makefile(mode, buffering=0)))

    def close(self):
        self.raw.close()


class _Connection(http.client.HTTPSConnection):
    def __init__(self, host, *, context, ingress, timeout):
        super().__init__(host, context=context, timeout=timeout)
        self.ingress = ingress
        self.deadline = time.monotonic() + 30

    def connect(self):
        raw = socket.create_connection((self.ingress, 443), self.timeout)
        try:
            raw.settimeout(max(0.001, min(15, self.deadline - time.monotonic())))
            tls = self._context.wrap_socket(raw, server_hostname=self.host)
            self.sock = _TimedSocket(tls, self.deadline)
        except Exception:
            raw.close()
            raise


class Session:
    """Construct after approval; callbacks are fetch and authenticate on this object."""
    def __init__(self, ca_file, ingress, owner, *, password_callback=None):
        try:
            address = ipaddress.IPv4Address(ingress)
            if not any(address in ipaddress.IPv4Network(network) for network in
                       ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
                raise ValueError()
            if not isinstance(owner, str) or not owner or len(owner) > 256:
                raise ValueError()
            self._context = _trusted_context(ca_file)
        except Exception:
            raise SessionError("Trusted public root, RFC1918 ingress and Owner required") from None
        self._ingress = ingress
        self._owner = owner
        self._password_callback = password_callback
        self._auth_attempted = False
        self._closed = False
        self._jars = {origin: http.cookiejar.CookieJar() for origin in ORIGINS}

    def __enter__(self):
        if self._closed:
            raise SessionError("Session closed")
        return self

    def __exit__(self, *ignored):
        self.close()

    def close(self):
        for jar in self._jars.values():
            jar.clear()
        self._password_callback = None
        self._closed = True

    @staticmethod
    def _url(url):
        if (not isinstance(url, str) or len(url) > 16384 or "\\" in url
                or any(ord(c) < 33 or ord(c) > 126 for c in url)
                or any(code in url.lower() for code in ("%00", "%0a", "%0d", "%5c"))):
            raise SessionError("Untrusted HTTPS target")
        parsed = urlsplit(url)
        origin = parsed.scheme + "://" + parsed.netloc
        if (origin not in ORIGINS or parsed.fragment or not parsed.path.startswith("/")
                or parsed.path.startswith("//")):
            raise SessionError("Untrusted HTTPS target")
        return parsed, origin

    def _request(self, url, method="GET", body=None, headers=None):
        if self._closed:
            raise SessionError("Session closed")
        parsed, origin = self._url(url)
        if body is not None and len(body) > MAX_BODY:
            raise SessionError("HTTPS request exceeds bound")
        request = Request(url, data=body, method=method)
        jar = self._jars[origin]
        jar.add_cookie_header(request)
        outgoing = dict(headers or {})
        if request.has_header("Cookie"):
            outgoing["Cookie"] = request.get_header("Cookie")
        outgoing["Origin"] = origin
        connection = _Connection(parsed.hostname, context=self._context, ingress=self._ingress, timeout=15)
        response = None
        try:
            connection.request(method, parsed.path + ("?" + parsed.query if parsed.query else ""), body=body, headers=outgoing)
            response = connection.getresponse()
            raw = response.read(MAX_BODY + 1)
            if len(raw) > MAX_BODY:
                raise SessionError("HTTPS response exceeds bound")
            jar.extract_cookies(response, request)
            # Pinned Homarr emits these non-authentication preferences without
            # Secure. Discard them rather than sending any insecure cookie.
            if origin == HOME:
                for cookie in list(jar):
                    if not cookie.secure and cookie.name in {"homarr.color-scheme", "homarr.locale"}:
                        jar.clear(cookie.domain, cookie.path, cookie.name)
            cookies = [cookie for private_jar in self._jars.values() for cookie in private_jar]
            if (len(cookies) > 64 or sum(len(c.name) + len(c.value or "") for c in cookies) > 65536
                    or any(not c.secure or len(c.name) + len(c.value or "") > 8192
                           or (c.name.startswith("__Host-") and (c.domain_specified or c.path != "/"))
                           for c in cookies)):
                raise SessionError("Unsafe cookie state")
            return response.status, raw.decode("utf-8"), response.headers
        finally:
            try:
                if response is not None:
                    response.close()
            finally:
                connection.close()

    def fetch(self, path, *, method="GET", value=None):
        try:
            if (not isinstance(path, str) or not path.startswith("/") or path.startswith("//")
                    or method not in {"GET", "POST"} or (method == "GET" and value is not None)):
                raise SessionError("Invalid Homarr request")
            body = None if value is None else json.dumps(value, separators=(",", ":")).encode()
            status, text, _ = self._request(HOME + path, method, body, {"Content-Type": "application/json"})
            if 300 <= status < 400:
                raise SessionError("API redirects refused")
            return {"status": status, "body": text if 200 <= status < 300 else ""}
        except Exception:
            for jar in self._jars.values():
                jar.clear()
            raise SessionError("Homarr HTTPS request failed; do not automatically retry") from None

    def _json(self, url, value=None, *, form=False):
        headers = {"Content-Type": "application/json"}
        body = None
        if value is not None:
            body = json.dumps(value, separators=(",", ":")).encode()
            if form:
                body = urlencode(value).encode()
                headers = {"Content-Type": "application/x-www-form-urlencoded", "X-Auth-Return-Redirect": "1"}
        status, text, _ = self._request(url, "GET" if value is None else "POST", body, headers)
        if status != 200:
            raise SessionError("Authentication endpoint refused")
        document = json.loads(text)
        if not isinstance(document, dict):
            raise SessionError("Invalid authentication response")
        return document

    def _navigate(self, url):
        for _ in range(12):
            parsed, origin = self._url(url)
            if origin not in {HOME, AUTH}:
                raise SessionError("OIDC target refused")
            status, _, headers = self._request(url)
            if status == 200:
                return url
            if status not in {302, 303, 307, 308} or not headers.get("Location"):
                raise SessionError("OIDC navigation refused")
            url = urljoin(url, headers["Location"])
        raise SessionError("OIDC redirect limit exceeded")

    def _flow(self, url, path):
        parsed, origin = self._url(url)
        query = parse_qs(parsed.query, strict_parsing=True)
        if (origin != AUTH or parsed.path != path or set(query) != {"flow", "flow_id"}
                or query["flow"] != ["openid_connect"] or len(query["flow_id"]) != 1):
            raise SessionError("Unsupported Authelia flow")
        flow = query["flow_id"][0]
        if str(UUID(flow)) != flow:
            raise SessionError("Unsupported Authelia flow")
        return flow

    def _service(self, url, value=None):
        document = self._json(url, value)
        if document.get("status") != "OK" or not isinstance(document.get("data"), dict):
            raise SessionError("Authelia authentication or additional factor required")
        return document["data"]

    def authenticate(self):
        """Drive pinned one-factor Owner flow; servers own OIDC/PKCE/token checks.

        Only call after approved onboarding claim/group creation. No browser handoff,
        token exchange, provider implementation, or credential retry is performed.
        """
        if self._auth_attempted:
            raise SessionError("Owner authentication already attempted; recovery required")
        self._auth_attempted = True
        callback, self._password_callback = self._password_callback or _prompt_password, None
        try:
            csrf = self._json(HOME + "/api/auth/csrf")["csrfToken"]
            if not isinstance(csrf, str) or not csrf or len(csrf) > 4096:
                raise SessionError("Invalid sign-in CSRF response")
            target = self._json(HOME + "/api/auth/signin/oidc",
                                {"csrfToken": csrf, "callbackUrl": HOME + "/"}, form=True)["url"]
            parsed, origin = self._url(target)
            if origin != AUTH or parsed.path != "/api/oidc/authorization":
                raise SessionError("Untrusted OIDC authorization endpoint")
            landing = self._navigate(target)
            flow = self._flow(landing, "/")
            password = callback()
            try:
                if not isinstance(password, str) or not password or len(password) > 4096:
                    raise SessionError("Private password source required")
                result = self._service(AUTH + "/api/firstfactor", {
                    "username": self._owner, "password": password, "keepMeLoggedIn": False,
                    "flow": "openid_connect", "flowID": flow,
                })
            finally:
                password = None
                callback = None
            landing = self._navigate(result["redirect"])
            consent_flow = self._flow(landing, "/consent/openid/decision")
            if consent_flow != flow:
                raise SessionError("Authelia flow changed")
            consent_url = AUTH + "/api/oidc/consent?" + urlencode({"flow_id": flow})
            consent = self._service(consent_url)
            claims = consent.get("claims") or []
            essential = consent.get("essential_claims") or []
            allowed_claims = {"sub", "email", "email_verified", "preferred_username", "name", "groups"}
            if (consent.get("client_id") != "homarr" or consent.get("require_login") is not False
                    or set(consent.get("scopes", [])) != {"openid", "profile", "email", "groups"}
                    or consent.get("audience") or consent.get("resource")
                    or not isinstance(claims, list) or not isinstance(essential, list)
                    or not set(claims + essential) <= allowed_claims):
                raise SessionError("Unapproved consent or reauthentication required")
            result = self._service(AUTH + "/api/oidc/consent", {
                "client_id": consent["client_id"], "flow_id": flow, "consent": True,
                "pre_configure": False, "claims": consent.get("claims") or [],
            })
            self._navigate(result["redirect_uri"])
            user = self._json(HOME + "/api/auth/session").get("user")
            if not isinstance(user, dict) or not user.get("id") or user.get("name") != self._owner:
                raise SessionError("Owner session not established")
        except Exception:
            for jar in self._jars.values():
                jar.clear()
            raise SessionError("Owner OIDC failed or unsupported interaction required; recovery required") from None
        finally:
            callback = None
