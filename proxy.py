#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
git-lfs-r2-proxy —— 用 Python 标准库实现的 Git LFS 服务器，后端为 Cloudflare R2
（任何 S3 兼容存储都适用）。

架构:
    git lfs client ──batch API──▶ 本代理 ──▶ 返回 R2 预签名 URL
                          │
                          └──直接访问 R2 预签名 URL──▶ 上传/下载真实文件

用法:
    1. 启动:
       python3 proxy.py            # 默认监听 127.0.0.1:8080
       # 可选环境变量: LFS_PROXY_HOST / LFS_PROXY_PORT

    2. 在 git 仓库里配置 (AK/SK 为 R2 的 Access Key ID / Secret Access Key):
       git config lfs.url 'http://<AK>:<SK>@127.0.0.1:8080/<accountid>.r2.cloudflarestorage.com/<桶名>'
       git config lfs.locksverify false

    3. 迁移已有 LFS 对象 (从 GitHub LFS 搬到 R2):
       git lfs fetch --all          # 先把 GitHub 上的对象拉到本地
       git lfs push --all origin    # 再全部推到 R2

    4. 让新环境 clone 后自动取文件: 把 lfs.url 写进 .lfsconfig 并提交
       git config -f .lfsconfig lfs.url 'http://<AK>:<SK>@<代理地址>/<endpoint>/<桶名>'
       git add .lfsconfig && git commit -m "use R2 LFS" && git push

安全提醒:
    - lfs.url 里带着 AK/SK，等于桶的访问凭证，请勿公开暴露。
      本机用 127.0.0.1；跨机器必须放内网 / VPN / SSH 隧道 / TLS 后面。
    - 对象以 oid 为 key 存在桶里，与官方 git-lfs-s3-proxy 的布局兼容。
"""

import base64
import hashlib
import hmac
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote, urlsplit

SERVICE = "s3"
REGION = "auto"                 # R2 对 region 不敏感，约定用 auto
PRESIGN_EXPIRY = 86400          # 预签名 URL 有效期 24h，够传大文件
EXECUTOR = ThreadPoolExecutor(max_workers=16)


# ---------------------------------------------------------------- SigV4
def _hmac(key, msg):
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def _sha256_hex(data):
    if isinstance(data, str):
        data = data.encode()
    return hashlib.sha256(data).hexdigest()


def _scope(datestamp):
    return f"{datestamp}/{REGION}/{SERVICE}/aws4_request"


def _signing_key(secret, datestamp):
    k = _hmac(("AWS4" + secret).encode(), datestamp)
    k = _hmac(k, REGION)
    k = _hmac(k, SERVICE)
    return _hmac(k, "aws4_request")


def presign(ak, sk, method, host, bucket, key, expiry=PRESIGN_EXPIRY):
    """生成 S3 兼容的预签名 URL（R2 直接可用）。"""
    amzdate = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    datestamp = amzdate[:8]
    scope = _scope(datestamp)
    uri = "/" + bucket + "/" + quote(key, safe="/")

    params = {
        "X-Amz-Algorithm": "AWS4-HMAC-SHA256",
        "X-Amz-Credential": f"{ak}/{scope}",
        "X-Amz-Date": amzdate,
        "X-Amz-Expires": str(expiry),
        "X-Amz-SignedHeaders": "host",
    }
    qs = "&".join(f"{k}={quote(v, safe='')}" for k, v in sorted(params.items()))
    creq = "\n".join([method, uri, qs, f"host:{host}\n", "host", "UNSIGNED-PAYLOAD"])
    sts = "\n".join(["AWS4-HMAC-SHA256", amzdate, scope, _sha256_hex(creq)])
    sig = hmac.new(_signing_key(sk, datestamp), sts.encode(), hashlib.sha256).hexdigest()

    params["X-Amz-Signature"] = sig
    qs = "&".join(f"{k}={quote(v, safe='')}" for k, v in sorted(params.items()))
    return f"https://{host}{uri}?{qs}"


def head_exists(ak, sk, host, bucket, key):
    """SigV4 签名 HEAD，检查对象是否已存在于 R2。"""
    amzdate = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    datestamp = amzdate[:8]
    scope = _scope(datestamp)
    uri = "/" + bucket + "/" + quote(key, safe="/")
    creq = "\n".join(["HEAD", uri, "", f"host:{host}\n", "host", _sha256_hex("")])
    sts = "\n".join(["AWS4-HMAC-SHA256", amzdate, scope, _sha256_hex(creq)])
    sig = hmac.new(_signing_key(sk, datestamp), sts.encode(), hashlib.sha256).hexdigest()
    auth = f"AWS4-HMAC-SHA256 Credential={ak}/{scope}, SignedHeaders=host, Signature={sig}"
    try:
        conn = HTTPSConnection(host, timeout=20)
        conn.request("HEAD", uri, headers={"Host": host, "Authorization": auth})
        ok = conn.getresponse().status == 200
        conn.close()
        return ok
    except Exception:
        return False


# ---------------------------------------------------------------- HTTP
class Handler(BaseHTTPRequestHandler):
    server_version = "git-lfs-r2-proxy/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):          # 精简日志
        sys.stderr.write("[%s] %s\n" % (time.strftime("%H:%M:%S"), fmt % args))

    # -- 工具 --------------------------------------------------------
    def _auth(self):
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Basic "):
            try:
                raw = base64.b64decode(auth[6:]).decode("utf-8")
                ak, sk = raw.split(":", 1)
                if ak and sk:
                    return ak, sk
            except Exception:
                pass
        return None

    def _route(self):
        """路径格式: /<endpoint>/<bucket>/objects/<batch|oid|oid/verify>"""
        path = urlsplit(self.path).path
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 4 and parts[2] == "objects":
            return parts[0], parts[1], parts[3]          # endpoint, bucket, action
        return None

    def _send(self, code, body=b"", ctype="application/vnd.git-lfs+json", extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _no_auth(self):
        """LFS 规范: 未带凭证返回 401 + Lfs-Authenticate 质询。"""
        self.send_response(401)
        self.send_header("Content-Type", "application/vnd.git-lfs+json")
        self.send_header("Lfs-Authenticate", 'Basic realm="git-lfs-r2-proxy"')
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_json(self, code, obj):
        self._send(code, json.dumps(obj).encode())

    # -- LFS batch ----------------------------------------------------
    def _handle_batch(self, ak, sk, endpoint, bucket):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return self._send_json(400, {"message": "invalid batch request"})

        op = req.get("operation", "download")
        objects = req.get("objects", [])

        hash_algo = req.get("hash_algo", "sha256")
        if hash_algo != "sha256":
            return self._send_json(409, {
                "message": f"Hash algorithm '{hash_algo}' is not supported. "
                            "Only 'sha256' is currently supported."})

        def make_entry(o, op):
            oid = o.get("oid", "")
            entry = {"oid": oid, "size": o.get("size", 0),
                     "authenticated": True, "expires_in": PRESIGN_EXPIRY}
            if op == "upload":
                entry["actions"] = {"upload": {
                    "href": presign(ak, sk, "PUT", endpoint, bucket, oid),
                    "header": {}}}
            elif head_exists(ak, sk, endpoint, bucket, oid):
                entry["actions"] = {"download": {
                    "href": presign(ak, sk, "GET", endpoint, bucket, oid),
                    "header": {}}}
            else:
                entry["error"] = {"code": 404, "message": "object not found"}
            return entry

        if op == "upload":
            resp_objects = [make_entry(o, "upload") for o in objects]
        else:  # download: 检查对象是否存在，存在才给下载链接
            resp_objects = list(EXECUTOR.map(lambda o: make_entry(o, "download"), objects))

        self._send_json(200, {"transfer": "basic", "hash_algo": "sha256",
                              "objects": resp_objects})

    # -- 路由 --------------------------------------------------------
    def do_POST(self):
        if urlsplit(self.path).path == "/":
            return self._send(200, b"git-lfs-r2-proxy ok")
        route = self._route()
        if not route:
            return self._send_json(404, {"message": "not found"})
        creds = self._auth()
        if not creds:
            return self._no_auth()
        endpoint, bucket, action = route
        if action == "batch":
            return self._handle_batch(*creds, endpoint, bucket)
        if action.endswith("/verify"):          # 客户端上传后的可选校验
            return self._send(200)
        return self._send_json(404, {"message": "not found"})

    def do_GET(self):
        if urlsplit(self.path).path == "/":
            return self._send(200, b"git-lfs-r2-proxy ok", ctype="text/plain")
        route = self._route()
        if not route:
            return self._send_json(404, {"message": "not found"})
        creds = self._auth()
        if not creds:
            return self._no_auth()
        endpoint, bucket, action = route
        if action == "batch":
            return self._send_json(405, {"message": "method not allowed"})
        # 兜底路径: 直接访问 /objects/<oid> 时 302 到预签名下载
        url = presign(creds[0], creds[1], "GET", endpoint, bucket, action)
        self._send(302, extra={"Location": url})

    def do_PUT(self):
        route = self._route()
        if not route:
            return self._send_json(404, {"message": "not found"})
        creds = self._auth()
        if not creds:
            return self._no_auth()
        endpoint, bucket, action = route
        if action == "batch":
            return self._send_json(405, {"message": "method not allowed"})
        # 兜底路径: 307 到预签名上传 (正常流程走 batch 返回的直连 URL, 不会到这)
        url = presign(creds[0], creds[1], "PUT", endpoint, bucket, action)
        self._send(307, extra={"Location": url})


# ---------------------------------------------------------------- main
def main():
    host = os.environ.get("LFS_PROXY_HOST", "127.0.0.1")
    port = int(os.environ.get("LFS_PROXY_PORT", "8080"))
    srv = ThreadingHTTPServer((host, port), Handler)
    print(f"git-lfs-r2-proxy listening on http://{host}:{port}")
    print("配置示例:")
    print(f"  git config lfs.url 'http://<AK>:<SK>@{host}:{port}/<accountid>.r2.cloudflarestorage.com/<bucket>'")
    print("  git config lfs.locksverify false")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
