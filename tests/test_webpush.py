import base64
import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


def decode_url64(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class WebPushTests(unittest.TestCase):
    def test_vapid_signature_and_key_survive_restart(self):
        from app import server

        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            with ThreadPoolExecutor(4) as pool:
                keys = list(pool.map(server.push_key, [directory] * 4))
            self.assertEqual(len(set(keys)), 1)
            server.push_key.cache_clear()
            self.assertEqual(server.push_key(directory), keys[0])
            self.assertEqual(len(decode_url64(keys[0])), 65)
            origin = "https://web.push.apple.com"
            subject = "https://wuyoupaiban.cn"
            header = server.vapid_header(directory, origin, subject, 100)
            token, key = header.removeprefix("vapid t=").split(", k=")
            self.assertEqual(key, keys[0])
            head, claims, signature = token.split(".")
            self.assertEqual(json.loads(decode_url64(claims)), {"aud": origin, "sub": subject, "exp": 108 * 3600})
            raw = decode_url64(signature)
            self.assertEqual(len(raw), 64)
            integers = bytearray()
            for half in (raw[:32], raw[32:]):
                half = half.lstrip(b"\0") or b"\0"
                if half[0] & 128:
                    half = b"\0" + half
                integers.extend(bytes([2, len(half)]) + half)
            sig = directory / "sig.der"
            sig.write_bytes(bytes([48, len(integers)]) + integers)
            pub = directory / "public.pem"
            pub.write_bytes(server.run_openssl(["pkey", "-in", str(directory / "webpush-vapid.pem"), "-pubout"]))
            self.assertIn(b"Verified OK", server.run_openssl(["dgst", "-sha256", "-verify", str(pub),
                          "-signature", str(sig)], (head + "." + claims).encode()))

    def test_only_push_provider_origins_are_allowed(self):
        from app import server

        for url in ["https://example.org/private", "https://fcm.googleapis.com:8080/path",
                    "https://fcm.googleapis.com.example.org/path", "http://web.push.apple.com/path"]:
            with self.assertRaises(ValueError):
                server.push_endpoint(url)
