"""HTTP 分发路径上的未捕获异常：记录完整 traceback，安全地收尾连接。

未写响应头时回 500 JSON；已经写出响应头时关闭连接，不追加第二个响应。settings.json
损坏引发的 SettingsError 同样走这条路，响应里不出现文件路径。
"""
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))
_TMP = tempfile.mkdtemp(prefix="wb-http-errors-")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "accounts")
os.environ["WB_PROXY_USAGE_DIR"] = _TMP

import wb_proxy as proxy  # noqa: E402
import wb_settings  # noqa: E402


class BoomHandler(proxy.Handler):
    """在两个位置各抛一次异常：响应前与响应头写出后。"""

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/boom":
            raise RuntimeError("probe failure")
        if path == "/partial":
            self.send_response(200)
            self.send_header("Content-Length", "100")
            self.end_headers()
            self.wfile.flush()
            raise RuntimeError("late failure")
        return super().do_GET()


class HttpErrorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), BoomHandler)
        cls.server.daemon_threads = True
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def request(self, raw, wait=5):
        sock = socket.create_connection(("127.0.0.1", self.port))
        sock.settimeout(wait)
        sock.sendall(raw)
        data = b""
        try:
            while True:
                piece = sock.recv(65536)
                if not piece:
                    break
                data += piece
                head, separator, rest = data.partition(b"\r\n\r\n")
                if not separator:
                    continue
                length = 0
                for line in head.split(b"\r\n")[1:]:
                    name, _, value = line.partition(b":")
                    if name.strip().lower() == b"content-length":
                        length = int(value)
                if len(rest) >= length:
                    break
        except (socket.timeout, ConnectionResetError):
            pass
        finally:
            sock.close()
        return data

    def capture(self, raw, wait=5):
        logs = []
        with mock.patch.object(proxy, "log", logs.append):
            data = self.request(raw, wait=wait)
        return data, "\n".join(logs)

    def test_an_unhandled_exception_returns_json_500(self):
        data, logs = self.capture(
            b"GET /boom?key=SECRETLEAK HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
        self.assertTrue(data.startswith(b"HTTP/1.1 500"), data[:200])
        payload = json.loads(data.split(b"\r\n\r\n", 1)[1])
        self.assertEqual(payload["error"]["message"], "internal server error")
        self.assertEqual(payload["error"]["type"], "server_error")
        self.assertIn("Traceback", logs)
        self.assertIn("RuntimeError: probe failure", logs)
        self.assertNotIn("SECRETLEAK", logs)

    def test_an_exception_after_headers_closes_the_connection(self):
        data, logs = self.capture(
            b"GET /partial HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n",
            wait=5)
        self.assertTrue(data.startswith(b"HTTP/1.1 200"), data[:200])
        # 头已经发出，不能再写第二个响应。
        self.assertNotIn(b"HTTP/1.1 500", data)
        self.assertIn("RuntimeError: late failure", logs)

    def test_a_key_request_with_an_unreadable_key_list_gets_401(self):
        directory = tempfile.mkdtemp(prefix="wb-http-settings-")
        self.addCleanup(shutil.rmtree, directory, True)
        with mock.patch.object(proxy, "ACCOUNTS_DIR", directory):
            os.makedirs(directory, exist_ok=True)
            with open(wb_settings.settings_path(directory), "w",
                      encoding="utf-8") as fh:
                fh.write("{broken")
            data, _logs = self.capture(
                b"GET /v1/models HTTP/1.1\r\nHost: x\r\n"
                b"Authorization: Bearer any-key\r\nConnection: close\r\n\r\n")
        self.assertTrue(data.startswith(b"HTTP/1.1 401"), data[:200])
        payload = json.loads(data.split(b"\r\n\r\n", 1)[1])
        self.assertIn("invalid api key", payload["error"]["message"])

    def test_a_corrupt_settings_file_answers_500_without_the_path(self):
        directory = tempfile.mkdtemp(prefix="wb-http-settings-")
        self.addCleanup(shutil.rmtree, directory, True)
        with mock.patch.object(proxy, "ACCOUNTS_DIR", directory):
            token = proxy.PANEL.create()
            os.makedirs(directory, exist_ok=True)
            path = wb_settings.settings_path(directory)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("{broken")
            data, logs = self.capture(
                ("GET /panel/status HTTP/1.1\r\nHost: x\r\nX-Panel-Token: %s\r\n"
                 "Connection: close\r\n\r\n" % token).encode("latin-1"))
        self.assertTrue(data.startswith(b"HTTP/1.1 500"), data[:200])
        body = data.split(b"\r\n\r\n", 1)[1]
        self.assertNotIn(directory.encode("utf-8"), body)
        self.assertNotIn(b"settings.json", body)
        payload = json.loads(body)
        self.assertEqual(payload["error"]["message"],
                         "settings file is unreadable; see the server log")
        self.assertIn("SettingsError", logs)
        self.assertIn(path, logs)


if __name__ == "__main__":
    try:
        unittest.main(verbosity=2)
    finally:
        shutil.rmtree(_TMP, ignore_errors=True)
