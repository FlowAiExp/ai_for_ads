"""Small authenticated client for the DSH Web RPC protocol. No SDK/subprocess."""
from __future__ import annotations

import http.cookiejar
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

DEFAULT_URL = os.environ.get("DSH_BASE_URL") or "http://127.0.0.1:63646/"


class DshError(RuntimeError):
    def __init__(self, message, code=None):
        super().__init__(message)
        self.code = code


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class DshWeb:
    def __init__(self, base_url: str, cookie_file: Path, auto_token: str | None = None):
        url = urllib.parse.urlsplit(base_url)
        if url.scheme not in {"http", "https"} or not url.netloc or url.query or url.fragment or url.username:
            raise DshError("DSH URL must be an HTTP(S) root without credentials, query or fragment")
        self.base = base_url.rstrip("/") + "/"
        self.origin = f"{url.scheme}://{url.netloc}"
        self.cookie_file = cookie_file
        self.auto_token = (
            auto_token
            if auto_token is not None
            else (os.environ.get("DSH_LOGIN_TOKEN") or os.environ.get("DSH_LOGIN_LINK") or "").strip()
        )
        self.jar = http.cookiejar.MozillaCookieJar(str(cookie_file))
        if cookie_file.exists():
            if cookie_file.stat().st_mode & 0o077:
                raise DshError("Cookie file must be private: chmod 600 " + str(cookie_file))
            self.jar.load(ignore_discard=True)
        # Do not follow redirects with credentials or send localhost via a proxy.
        self.opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({}), urllib.request.HTTPCookieProcessor(self.jar), NoRedirect())

    def login(self, link_or_token: str):
        supplied = link_or_token.strip()
        if "://" in supplied:
            url = urllib.parse.urlsplit(supplied)
            if f"{url.scheme}://{url.netloc}" != self.origin or url.path != urllib.parse.urlsplit(self.base).path:
                raise DshError("Login link must belong to the configured DSH root")
            token = urllib.parse.parse_qs(url.query).get("token", [""])[0]
        else:
            token = supplied
        if not token:
            raise DshError("A DSH login token or login link is required")
        url = self.base + "?" + urllib.parse.urlencode({"token": token})
        req = urllib.request.Request(url, headers={"Origin": self.origin})
        try:
            with self.opener.open(req, timeout=20) as response:
                status = response.status
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.close()
        if status != 303 or not list(self.jar):
            raise DshError("DSH login failed; obtain a fresh link from Settings → Remote connection")
        self.cookie_file.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Create privately before CookieJar writes any bytes.
        fd = os.open(self.cookie_file, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(fd)
        os.chmod(self.cookie_file, 0o600)
        self.jar.save(ignore_discard=True, ignore_expires=True)

    def _json(self, path: str, body: bytes, content_type: str, timeout: float, _retried: bool = False):
        if not list(self.jar) and self.auto_token and not _retried:
            self.login(self.auto_token)
        req = urllib.request.Request(self.base + path, data=body, headers={
            "Content-Type": content_type, "Origin": self.origin, "Accept": "application/json"})
        try:
            with self.opener.open(req, timeout=timeout) as response:
                return json.load(response)
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.close()
            if status == 401:
                if self.auto_token and not _retried:
                    self.login(self.auto_token)
                    return self._json(path, body, content_type, timeout, _retried=True)
                raise DshError("DSH authentication expired; run login again") from None
            raise DshError(f"DSH HTTP {status}; request was not automatically retried") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise DshError("DSH connection failed or timed out; submission may have been accepted. Do not blindly resubmit") from None
        except ValueError:
            raise DshError("DSH returned invalid JSON") from None

    def rpc(self, method: str, args: dict, channel: str = "api", timeout: float = 30):
        request_id = str(uuid.uuid4())
        envelope = {"type": "client-request", "rpcId": request_id,
                    "method": method, "payload": {"args": args}}
        reply = self._json(f"{channel}/{method}", json.dumps(envelope, ensure_ascii=False).encode(),
                           "application/json", timeout)
        if reply.get("type") != "server-response" or reply.get("rpcId") != request_id:
            raise DshError("DSH response identity mismatch")
        result = reply.get("result", {})
        if result.get("ok") is not True:
            error = result.get("error", {})
            code = error.get("code", "unknown")
            raise DshError(f"{code}: {error.get('message', 'DSH request failed')}", code=code)
        return result.get("value")

    def request(self, method: str, request: dict, **kwargs):
        return self.rpc(method, {"request": request}, **kwargs)

    def upload_image(self, session_id: str, path: Path):
        """Session-scoped prompt attachment for text stages step0-step1 only.

        Stage step_final product images use the separate chunked `video/upload` RPC in
        video_stage._upload_product, which snapshots server-side assets; the two
        paths have different lifetimes and audit trails by design."""
        import mimetypes
        media_type = mimetypes.guess_type(path.name)[0]
        # Trust content over extension: clients often hand us JPEGs named *.png.
        with path.open("rb") as fh:
            magic = fh.read(12)
        if magic.startswith(b"\x89PNG\r\n\x1a\n"):
            media_type = "image/png"
        elif magic.startswith(b"\xff\xd8\xff"):
            media_type = "image/jpeg"
        elif magic[:4] == b"RIFF" and magic[8:12] == b"WEBP":
            media_type = "image/webp"
        if media_type not in {"image/png", "image/jpeg", "image/webp"}:
            raise DshError("Only PNG/JPEG/WebP prompt images are accepted")
        query = urllib.parse.urlencode({"sessionId": session_id, "name": path.name, "mediaType": media_type})
        reply = self._json("api/session/uploadFileBinary?" + query, path.read_bytes(), "application/octet-stream", 60)
        if reply.get("ok") is not True:
            error = reply.get("error", {})
            raise DshError(f"Image upload failed: {error.get('code', 'unknown')}")
        return {"type": "file", "receiptId": reply["value"]["receiptId"]}
