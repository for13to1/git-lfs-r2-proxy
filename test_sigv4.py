#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SigV4 预签名 URL 的已知答案测试（零第三方依赖）。

参考向量由 AWS 官方 SDK (botocore) 在固定时间戳下生成，
用于验证 proxy.presign() 的签名实现与官方算法一致。

运行:
    python3 -m unittest test_sigv4 -v
"""

import time
import unittest

import proxy

AK = "AKIAIOSFODNN7EXAMPLE"
SK = "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"
HOST = "abc123.r2.cloudflarestorage.com"
BUCKET = "my-bucket"
KEY = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
EXPIRY = 86400

# (method, X-Amz-Date, expected signature) —— 由 botocore 生成
VECTORS = [
    ("GET", "20260830T044613Z",
     "217a71808a1c24eeefc65d63a46f2bf90b2f9b7b925ff4ccb5ae69cec4d76075"),
    ("PUT", "20260830T044613Z",
     "2f640793cd0ee4de37ac08b2c5a41eab837e3d4b2c83660a2cb5e98392b4fdb0"),
]


class TestPresign(unittest.TestCase):
    def test_known_vectors(self):
        for method, amzdate, expected in VECTORS:
            with self.subTest(method=method):
                t = time.strptime(amzdate, "%Y%m%dT%H%M%SZ")
                orig = time.gmtime
                time.gmtime = lambda: t
                try:
                    url = proxy.presign(AK, SK, method, HOST, BUCKET, KEY, expiry=EXPIRY)
                finally:
                    time.gmtime = orig
                self.assertIn(f"X-Amz-Signature={expected}", url)
                self.assertIn("X-Amz-Expires=86400", url)
                self.assertIn("X-Amz-SignedHeaders=host", url)
                self.assertIn("X-Amz-Algorithm=AWS4-HMAC-SHA256", url)


if __name__ == "__main__":
    unittest.main()
