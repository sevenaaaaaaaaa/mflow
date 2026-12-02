#!/usr/bin/env python3
"""safe_http.py — SSRF-hardened urllib wrapper (stdlib only).

Protections:
  1. Scheme allowlist (default: http, https only; rejects file/ftp/gopher/etc.).
  2. Rejects control characters and embedded credentials (userinfo@) in URLs.
  3. Optional host allowlist (exact host or leading-dot suffix, e.g. '.api.sanity.io').
  4. DNS resolution + IP boundary validation (unwraps IPv4-mapped IPv6):
     - Always blocks link-local / cloud metadata (169.254.0.0/16, fe80::/10),
       unspecified (0.0.0.0, ::), multicast, and reserved ranges.
     - By default blocks loopback (127.0.0.0/8, ::1) and private/CGNAT ranges
       (10/8, 172.16/12, 192.168/16, 100.64/10, fc00::/7).
     - `allow_loopback=True` permits loopback ONLY (for trusted server-env
       integrations such as local InsightFlow), still blocking private LAN and
       cloud metadata.
     - Explicit operator opt-in: `MFLOW_ALLOW_INTERNAL_HOSTS` (comma-separated
       hostnames) permits private/loopback targets for those hosts, still
       blocking link-local / cloud metadata.
  5. DNS rebinding defense: pins the TCP connection to a validated resolved IP
     while preserving the original Host header and TLS SNI/certificate hostname.
  6. Redirect validation: either blocks redirects (`allow_redirects=False`) or
     re-validates every redirect hop up to `max_redirects`.
  7. Compatible with `env_guard.install()` because requests execute through
     `urllib.request.OpenerDirector.open`.
"""
import http.client
import ipaddress
import os
import socket
import ssl
import urllib.parse
import urllib.request


class SSRFBlockedError(ValueError):
    """Raised when an outbound HTTP request violates SSRF URL/IP boundaries."""


def _allowed_internal_hosts():
    raw = os.environ.get("MFLOW_ALLOW_INTERNAL_HOSTS", "")
    return {h.strip().rstrip(".").lower() for h in raw.split(",") if h.strip()}


def _normalize_ip(addr):
    ip = ipaddress.ip_address(addr)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _is_forbidden_ip(ip, *, allow_loopback=False, allow_internal=False):
    # Cloud metadata & link-local (169.254.0.0/16, fe80::/10), multicast,
    # unspecified (0.0.0.0, ::) are NEVER allowed regardless of flags.
    if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return True
    if ip.is_loopback:
        return not (allow_loopback or allow_internal)
    if ip.is_private or ip.is_reserved:
        return not allow_internal
    if not ip.is_global:
        return not allow_internal
    return False


def _host_matches_allowlist(host, allowed_hosts):
    if not allowed_hosts:
        return True
    for pat in allowed_hosts:
        p = str(pat).strip().rstrip(".").lower()
        if not p:
            continue
        if p.startswith("."):
            if host.endswith(p) and len(host) > len(p):
                return True
        elif host == p:
            return True
    return False


def validate_url(
    url,
    *,
    allowed_schemes=("http", "https"),
    allowed_hosts=None,
    allow_loopback=False,
    allow_userinfo=False,
):
    """Validate URL syntax, scheme, host allowlist, and resolved IP addresses.

    Returns `(url, [validated_ip, ...])` or raises `SSRFBlockedError`.
    """
    if not isinstance(url, str) or not url.strip():
        raise SSRFBlockedError("URL 为空或类型无效")
    if any(ch in url for ch in ("\r", "\n", "\x00", "\t", " ")):
        raise SSRFBlockedError("URL 包含非法空白或控制字符")

    parsed = urllib.parse.urlsplit(url)
    scheme = (parsed.scheme or "").lower()
    schemes = {s.lower() for s in allowed_schemes}
    if scheme not in schemes:
        raise SSRFBlockedError(f"不允许的协议: {scheme or '(empty)'}")

    if not allow_userinfo and (parsed.username is not None or parsed.password is not None):
        raise SSRFBlockedError("URL 不允许包含内嵌凭据")

    raw_host = parsed.hostname
    if not raw_host:
        raise SSRFBlockedError("URL 缺少主机名")
    host = raw_host.rstrip(".").lower()
    if not host:
        raise SSRFBlockedError("URL 主机名无效")

    if not _host_matches_allowlist(host, allowed_hosts):
        raise SSRFBlockedError(f"目标主机不在白名单中: {host}")

    try:
        port = parsed.port or (443 if scheme == "https" else 80)
    except ValueError as e:
        raise SSRFBlockedError(f"URL 端口无效: {e}") from e

    internal_opt_in = host in _allowed_internal_hosts()

    # Fast-path IP literals without DNS lookup
    resolved_ips = []
    try:
        lit = _normalize_ip(host)
        if _is_forbidden_ip(lit, allow_loopback=allow_loopback, allow_internal=internal_opt_in):
            raise SSRFBlockedError(f"禁止访问非公网地址: {lit}")
        resolved_ips.append(str(lit))
        return url, resolved_ips
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise SSRFBlockedError(f"DNS 解析失败 ({host}): {e}") from e

    if not infos:
        raise SSRFBlockedError(f"DNS 未返回可用地址: {host}")

    seen = set()
    for info in infos:
        sockaddr = info[4]
        addr = sockaddr[0]
        # Strip IPv6 zone index if present
        if "%" in addr:
            addr = addr.split("%", 1)[0]
        ip = _normalize_ip(addr)
        if _is_forbidden_ip(ip, allow_loopback=allow_loopback, allow_internal=internal_opt_in):
            raise SSRFBlockedError(f"目标主机 {host} 解析到受限地址: {ip}")
        ip_s = str(ip)
        if ip_s not in seen:
            seen.add(ip_s)
            resolved_ips.append(ip_s)

    return url, resolved_ips


def _make_pinned_handlers(pin_map):
    """Build HTTP/HTTPS handlers that connect directly to validated IPs to prevent DNS rebinding."""

    class _PinnedHTTPConnection(http.client.HTTPConnection):
        def connect(self):
            if getattr(self, "_tunnel_host", None):
                return super().connect()
            key = (self.host or "").strip("[]").rstrip(".").lower()
            ips = pin_map.get(key)
            if not ips:
                raise SSRFBlockedError(f"未通过预校验的主机连接: {self.host}")
            last_err = None
            for ip in ips:
                try:
                    self.sock = socket.create_connection(
                        (ip, self.port), self.timeout, self.source_address
                    )
                    return
                except OSError as e:
                    last_err = e
            raise last_err or OSError(f"无法连接到 {self.host}")

    class _PinnedHTTPSConnection(http.client.HTTPSConnection):
        def connect(self):
            if getattr(self, "_tunnel_host", None):
                return super().connect()
            key = (self.host or "").strip("[]").rstrip(".").lower()
            ips = pin_map.get(key)
            if not ips:
                raise SSRFBlockedError(f"未通过预校验的主机连接: {self.host}")
            last_err = None
            raw_sock = None
            for ip in ips:
                try:
                    raw_sock = socket.create_connection(
                        (ip, self.port), self.timeout, self.source_address
                    )
                    break
                except OSError as e:
                    last_err = e
            if raw_sock is None:
                raise last_err or OSError(f"无法连接到 {self.host}")
            ctx = getattr(self, "_context", None) or ssl.create_default_context()
            try:
                self.sock = ctx.wrap_socket(raw_sock, server_hostname=self.host)
            except Exception:
                raw_sock.close()
                raise

    class _PinnedHTTPHandler(urllib.request.HTTPHandler):
        def http_open(self, req):
            return self.do_open(_PinnedHTTPConnection, req)

    class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
        def __init__(self, context=None):
            super().__init__(context=context)
            self._ssl_ctx = context

        def https_open(self, req):
            return self.do_open(
                lambda host, **kw: _PinnedHTTPSConnection(host, context=self._ssl_ctx, **kw),
                req,
            )

    return _PinnedHTTPHandler, _PinnedHTTPSHandler


def _make_redirect_handler(
    *,
    pin_map,
    allow_redirects,
    max_redirects,
    allowed_schemes,
    allowed_hosts,
    allow_loopback,
):
    class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
        def __init__(self):
            self._hops = 0

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not allow_redirects or max_redirects <= 0:
                try:
                    fp.close()
                except Exception:
                    pass
                raise SSRFBlockedError(f"禁止 HTTP 重定向 ({code})")
            self._hops += 1
            if self._hops > max_redirects:
                try:
                    fp.close()
                except Exception:
                    pass
                raise SSRFBlockedError(f"重定向次数超过上限 ({max_redirects})")
            target = urllib.parse.urljoin(req.full_url, newurl)
            try:
                _, ips = validate_url(
                    target,
                    allowed_schemes=allowed_schemes,
                    allowed_hosts=allowed_hosts,
                    allow_loopback=allow_loopback,
                )
            except Exception:
                try:
                    fp.close()
                except Exception:
                    pass
                raise
            host = (urllib.parse.urlsplit(target).hostname or "").strip("[]").rstrip(".").lower()
            pin_map[host] = ips
            return super().redirect_request(req, fp, code, msg, headers, target)

    return _SafeRedirectHandler()


def safe_urlopen(
    url_or_req,
    *,
    timeout=15,
    allowed_schemes=("http", "https"),
    allowed_hosts=None,
    allow_loopback=False,
    allow_redirects=True,
    max_redirects=5,
    context=None,
):
    """SSRF-safe drop-in replacement for `urllib.request.urlopen`."""
    if isinstance(url_or_req, urllib.request.Request):
        req = url_or_req
        url = req.full_url
    else:
        url = str(url_or_req)
        req = urllib.request.Request(url)

    _, ips = validate_url(
        url,
        allowed_schemes=allowed_schemes,
        allowed_hosts=allowed_hosts,
        allow_loopback=allow_loopback,
    )
    host = (urllib.parse.urlsplit(url).hostname or "").rstrip(".").lower()
    pin_map = {host: ips}

    http_h_cls, https_h_cls = _make_pinned_handlers(pin_map)
    redir_h = _make_redirect_handler(
        pin_map=pin_map,
        allow_redirects=allow_redirects,
        max_redirects=max_redirects,
        allowed_schemes=allowed_schemes,
        allowed_hosts=allowed_hosts,
        allow_loopback=allow_loopback,
    )
    opener = urllib.request.build_opener(http_h_cls(), https_h_cls(context=context), redir_h)
    return opener.open(req, timeout=timeout)
