"""媒体路由的 Key 归属、限额、别名与响应整形。

真实网关跑在测试线程里，产品目录、账号选择与出站函数全部替身：不联网、
不用真实账号。钉住的是几件会直接花用户积分或泄漏别人任务的事：

  - 过期、IP 不在白名单、配额用尽的 Key 不能提交或读取媒体；
  - 任务按写入时记下的 Key 过滤，跨 Key 的单任务查询返回 404；
  - 面板会话能看到全部任务；
  - 任务里的 url 是完整可请求的签名地址，凭 token 能取到内容；
  - 排队任务真正提交时复查额度并记账；队列上限把 waiting 也算进去；
  - 并发 1 时第二个请求排队，不会同时提交两条；
  - 图片 response_format 两个方向都按请求整形；
  - /media/tasks 等去前缀别名与 /v1 路径等价；
  - ?realm= 不能绕过 Key 的出口绑定。

Run with: python tests/_test_media_routes.py
"""
import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "app"))
sys.path.insert(0, HERE)

from _isolated_dirs import temp_dir  # noqa: E402

_TMP = temp_dir("wb-media-routes-")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "accounts")
os.environ["WB_PROXY_USAGE_DIR"] = os.path.join(_TMP, "usage")
os.environ["HOME"] = _TMP
os.environ["USERPROFILE"] = _TMP
os.makedirs(os.environ["ACCOUNTS_DIR"], exist_ok=True)
os.makedirs(os.environ["WB_PROXY_USAGE_DIR"], exist_ok=True)

import wb_media
import wb_media_client
import wb_media_routes as R
import wb_media_tasks
import wb_proxy as proxy
import wb_settings

KEY_A = "Bearer key-a"
KEY_B = "Bearer key-b"
KEY_EXPIRED = "Bearer key-expired"

IMAGE_MODEL = {
    "id": "hunyuan-image-alpha",
    "name": "生图",
    "tags": [wb_media.TAG_TEXT_TO_IMAGE],
}
VIDEO_MODEL = {
    "id": "kling-video-v3",
    "name": "文生视频",
    "tags": [wb_media.TAG_TEXT_TO_VIDEO],
    "videoGeneration": {
        "minSeconds": 4,
        "maxSeconds": 15,
        "defaultSeconds": 5,
        "resolutions": ["720P"],
        "aspectRatios": ["16:9"],
    },
}
CATALOG = [IMAGE_MODEL, VIDEO_MODEL]
PARAMS = {"seconds": 5, "resolution": "720P", "aspect_ratio": "16:9",
          "enable_audio": True, "image_to_video": False, "warnings": []}
VIDEO_BODY = {"prompt": "海边日落", "model": "kling-video-v3", "seconds": 5}

PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 16
PNG_B64 = base64.b64encode(PNG).decode("ascii")


class FakeAccount(object):
    uid = "acct-1"

    def __init__(self):
        self.successes = []
        self.errors = []

    def note_success(self, model=""):
        self.successes.append(model)

    def note_error(self, message, model=""):
        self.errors.append((model, message))


ACCOUNT = FakeAccount()


class MediaRouteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        proxy.log = lambda *args, **kwargs: None
        proxy.POOL = None
        proxy.API_KEY = None
        R._catalog = lambda realm: CATALOG
        R._pick_account = lambda realm, model, excluded: ACCOUNT
        wb_settings.set_media_config(proxy.ACCOUNTS_DIR, {
            "enabled": True,
            "realm": "cn",
            "image_max_per_minute": 120,
            "video_max_seconds": 15,
            "daily_credits_per_key": 0,
            "video_concurrency": 1,
        })
        wb_settings.set_api_keys(proxy.ACCOUNTS_DIR, [
            {"id": "k-a", "name": "A", "key": "key-a"},
            {"id": "k-b", "name": "B", "key": "key-b", "route": ["cn"]},
            {"id": "k-expired", "name": "过期", "key": "key-expired",
             "expires_at": int(time.time()) - 60},
            {"id": "k-ip", "name": "IP", "key": "key-ip",
             "ip_allowlist": ["10.0.0.0/24"]},
            {"id": "k-quota", "name": "配额", "key": "key-quota",
             "quota_tokens": 10},
        ])
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), proxy.Handler)
        cls.server.daemon_threads = True
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.port = cls.server.server_address[1]

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        R._SPEND.clear()
        R._TASKS = wb_media_tasks.MediaTaskStore(
            out_dir=tempfile.mkdtemp(dir=_TMP, prefix="store-"),
            autostart=False,
            resolve_account=lambda uid: None,
            logger=lambda message: None)
        R._TASKS.set_submitter(None)
        ACCOUNT.successes = []
        ACCOUNT.errors = []

    def request(self, method, path, body=None, headers=None, timeout=15):
        url = "http://127.0.0.1:%d%s" % (self.port, path)
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(url, data=data, method=method)
        request.add_header("Content-Type", "application/json")
        for name, value in (headers or {}).items():
            request.add_header(name, value)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def json_request(self, method, path, body=None, headers=None):
        status, raw = self.request(method, path, body, headers)
        return status, json.loads(raw.decode("utf-8")) if raw else None

    def panel_headers(self):
        return {"X-Panel-Token": proxy.PANEL.create()}

    def pending(self, key, prompt="x"):
        return R._TASKS.create_pending("kling-video-v3", PARAMS,
                                       {"prompt": prompt}, key=key)

    def completed_task(self, key, payload=b"\x00\x00\x00\x18ftypmp42"):
        store = R._TASKS
        os.makedirs(store.out_dir, exist_ok=True)
        task = store.create("kling-video-v3", PARAMS, "acct-1", VIDEO_BODY,
                            "up-1", key=key)
        path = os.path.join(store.out_dir, "video-%s-0.mp4" % task["id"])
        with open(path, "wb") as handle:
            handle.write(payload)
        store._update(task["id"], status="completed", videos=[path],
                      completed_at=int(time.time()))
        return task, path

    # ------------------------------------------------------------ 限额

    def test_expired_key_cannot_submit_media(self):
        with mock.patch.object(wb_media_client, "generate_image") as generate:
            status, body = self.json_request(
                "POST", "/v1/images/generations",
                {"model": "hunyuan-image-alpha", "prompt": "画一只猫"},
                {"Authorization": KEY_EXPIRED})
        self.assertEqual(status, 401)
        self.assertIn("过期", body["error"]["message"])
        generate.assert_not_called()

    def test_expired_key_cannot_read_media(self):
        status, body = self.json_request("GET", "/v1/media/tasks", headers={
            "Authorization": KEY_EXPIRED})
        self.assertEqual(status, 401)
        self.assertIn("过期", body["error"]["message"])

    def test_ip_allowlist_applies_to_media(self):
        status, body = self.json_request("GET", "/v1/media/tasks", headers={
            "Authorization": "Bearer key-ip"})
        self.assertEqual(status, 403)
        self.assertIn("白名单", body["error"]["message"])

    def test_key_quota_applies_to_media(self):
        os.makedirs(os.path.dirname(proxy.USAGE_LOG), exist_ok=True)
        with open(proxy.USAGE_LOG, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({
                "at": time.time(), "model": "m", "key_id": "k-quota",
                "ip": "127.0.0.1", "api": "chat", "status": 200,
                "outcome": "completed", "total_tokens": 100, "credit": 0.5,
            }) + "\n")
        status, body = self.json_request("GET", "/v1/media/tasks", headers={
            "Authorization": "Bearer key-quota"})
        self.assertEqual(status, 429)
        self.assertIn("配额", body["error"]["message"])

    # ------------------------------------------------------------ 归属

    def test_tasks_are_scoped_to_the_requesting_key(self):
        mine = self.pending("k-a", "mine")
        other = self.pending("k-b", "other")
        status, body = self.json_request("GET", "/v1/media/tasks", headers={
            "Authorization": KEY_A})
        self.assertEqual(status, 200)
        self.assertEqual([row["id"] for row in body["data"]], [mine["id"]])
        status, alias = self.json_request("GET", "/media/tasks", headers={
            "Authorization": KEY_A})
        self.assertEqual(status, 200)
        self.assertEqual([row["id"] for row in alias["data"]], [mine["id"]])
        self.assertNotIn(other["id"], [row["id"] for row in alias["data"]])

    def test_other_key_task_is_not_found(self):
        other = self.pending("k-b")
        status, _body = self.request("GET", "/v1/videos/%s" % other["id"],
                                     headers={"Authorization": KEY_A})
        self.assertEqual(status, 404)
        status, body = self.json_request(
            "GET", "/v1/videos/%s" % other["id"], headers={"Authorization": KEY_B})
        self.assertEqual(status, 200)
        self.assertEqual(body["id"], other["id"])
        status, body = self.json_request(
            "GET", "/videos/%s" % other["id"], headers={"Authorization": KEY_B})
        self.assertEqual(status, 200)
        self.assertEqual(body["id"], other["id"])

    def test_panel_sees_every_task(self):
        self.pending("k-a")
        self.pending("k-b")
        status, body = self.json_request("GET", "/v1/media/tasks",
                                         headers=self.panel_headers())
        self.assertEqual(status, 200)
        self.assertEqual(len(body["data"]), 2)

    def test_limit_is_validated_and_capped(self):
        self.pending("k-a")
        for value in ("abc", "0", "201"):
            status, body = self.json_request(
                "GET", "/v1/media/tasks?limit=%s" % value,
                headers={"Authorization": KEY_A})
            self.assertEqual(status, 400, value)
            self.assertIn("limit", body["error"]["message"])
        status, body = self.json_request("GET", "/v1/media/tasks?limit=1",
                                         headers={"Authorization": KEY_A})
        self.assertEqual(status, 200)
        self.assertEqual(len(body["data"]), 1)

    # ------------------------------------------------------------ 下载地址

    def test_completed_task_url_is_complete_and_downloadable(self):
        task, path = self.completed_task("k-a")
        status, body = self.json_request(
            "GET", "/v1/videos/%s" % task["id"], headers={"Authorization": KEY_A})
        self.assertEqual(status, 200)
        url = body["url"]
        self.assertTrue(url.startswith("/v1/media/content/%s?token=" % task["id"]), url)
        self.assertTrue(url.endswith("&index=0"), url)
        status, raw = self.request("GET", url)
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"\x00\x00\x00\x18ftypmp42")
        alias = url.replace("/v1/media/content/", "/media/content/", 1)
        status, raw = self.request("GET", alias)
        self.assertEqual(status, 200)
        self.assertEqual(raw, b"\x00\x00\x00\x18ftypmp42")

    # ------------------------------------------------------------ 出口绑定

    def test_realm_query_must_match_the_key_binding(self):
        status, body = self.json_request("GET", "/v1/media/models?realm=intl",
                                         headers={"Authorization": KEY_B})
        self.assertEqual(status, 400)
        self.assertIn("绑定", body["error"]["message"])
        status, _body = self.json_request("GET", "/v1/media/models?realm=cn",
                                          headers={"Authorization": KEY_B})
        self.assertEqual(status, 200)

    def test_models_alias_without_v1(self):
        status, body = self.json_request("GET", "/media/models",
                                         headers={"Authorization": KEY_A})
        self.assertEqual(status, 200)
        self.assertEqual(body["realm"], "cn")

    # ------------------------------------------------------------ 图片整形

    def test_response_format_url_from_upstream_b64(self):
        captured = {}

        def generate(account, body):
            captured["body"] = dict(body)
            return {"b64": PNG_B64}

        with mock.patch.object(wb_media_client, "generate_image", generate):
            status, body = self.json_request(
                "POST", "/v1/images/generations",
                {"model": "hunyuan-image-alpha", "prompt": "画一只猫",
                 "response_format": "url"},
                {"Authorization": KEY_A})
        self.assertEqual(status, 200)
        self.assertEqual(body["data"][0]["url"], "data:image/png;base64," + PNG_B64)
        # 客户端的 response_format 不改变发给上游的请求体。
        self.assertNotIn("response_format", captured["body"])
        self.assertEqual(captured["body"], {
            "model": "hunyuan-image-alpha", "prompt": "画一只猫",
            "size": "1024x1024", "n": 1})

    def test_response_format_b64_json_from_upstream_url(self):
        with mock.patch.object(wb_media_client, "generate_image",
                               return_value={"url": "https://cos/x.png"}), \
                mock.patch.object(wb_media_client, "fetch_bytes",
                                  return_value=PNG) as fetch:
            status, body = self.json_request(
                "POST", "/v1/images/generations",
                {"model": "hunyuan-image-alpha", "prompt": "画一只猫",
                 "response_format": "b64_json"},
                {"Authorization": KEY_A})
        self.assertEqual(status, 200)
        self.assertEqual(body["data"][0]["b64_json"], PNG_B64)
        fetch.assert_called_once()

    def test_response_format_url_keeps_upstream_url(self):
        with mock.patch.object(wb_media_client, "generate_image",
                               return_value={"url": "https://cos/x.png"}):
            status, body = self.json_request(
                "POST", "/v1/images/generations",
                {"model": "hunyuan-image-alpha", "prompt": "画一只猫",
                 "response_format": "url"},
                {"Authorization": KEY_A})
        self.assertEqual(status, 200)
        self.assertEqual(body["data"][0]["url"], "https://cos/x.png")

    # ------------------------------------------------------------ 排队与记账

    def test_queued_submission_refuses_when_quota_is_spent(self):
        task = {"realm": "cn", "model": "kling-video-v3", "key": "k-a",
                "seconds": 5, "body": {}}
        with mock.patch.object(R, "_spend_allowed", return_value=False), \
                mock.patch.object(R, "_pick_account") as pick, \
                mock.patch.object(wb_media_client, "submit_video") as submit:
            with self.assertRaises(wb_media.MediaError) as ctx:
                R._submit_video_task(task)
        self.assertEqual(ctx.exception.code, "NO_CREDIT")
        pick.assert_not_called()
        submit.assert_not_called()

    def test_queued_submission_records_the_spend(self):
        task = {"realm": "cn", "model": "kling-video-v3", "key": "k-a",
                "seconds": 5, "body": {}}
        with mock.patch.object(R, "_spend_allowed", return_value=True), \
                mock.patch.object(R, "_spend_add") as add, \
                mock.patch.object(R, "_pick_account", return_value=ACCOUNT), \
                mock.patch.object(wb_media_client, "submit_video",
                                  return_value={"taskId": "up-9"}):
            outcome = R._submit_video_task(task)
        self.assertEqual(outcome["upstream_id"], "up-9")
        add.assert_called_once()
        key, cost = add.call_args[0]
        self.assertEqual(key, "k-a")
        self.assertEqual(cost, wb_media.estimate_cost("video", 5))

    def test_pump_rejects_queued_task_when_quota_is_gone(self):
        store = R._TASKS
        store.set_submitter(R._submit_video_task)
        task = store.create_pending("kling-video-v3", PARAMS, VIDEO_BODY, key="k-a")
        with mock.patch.object(R, "_spend_allowed", return_value=False), \
                mock.patch.object(wb_media_client, "submit_video") as submit:
            store._pump()
        row = store.get(task["id"])
        self.assertEqual(row["status"], "rejected")
        self.assertIn("额度", row["error"])
        submit.assert_not_called()

    def test_pump_submits_queued_task_and_records_spend(self):
        store = R._TASKS
        store.set_submitter(R._submit_video_task)
        task = store.create_pending("kling-video-v3", PARAMS, VIDEO_BODY, key="k-a")
        with mock.patch.object(R, "_spend_add") as add, \
                mock.patch.object(wb_media_client, "submit_video",
                                  return_value={"taskId": "up-1"}):
            store._pump()
        row = store.get(task["id"])
        self.assertEqual(row["status"], "queued")
        self.assertEqual(row["upstream_id"], "up-1")
        add.assert_called_once()
        self.assertEqual(add.call_args[0][0], "k-a")

    def test_queued_video_does_not_spend_yet(self):
        R._TASKS.create("kling-video-v3", PARAMS, "acct-1", VIDEO_BODY,
                        "up-0", key="k-a")
        with mock.patch.object(R, "_spend_add") as add, \
                mock.patch.object(wb_media_client, "submit_video") as submit:
            status, body = self.json_request(
                "POST", "/v1/videos",
                {"model": "kling-video-v3", "prompt": "海边日落", "seconds": 5},
                {"Authorization": KEY_A})
        self.assertEqual(status, 202)
        self.assertEqual(body["queue_position"], 1)
        self.assertIn("未扣积分", body["hint"])
        add.assert_not_called()
        submit.assert_not_called()

    def test_queue_limit_counts_waiting_tasks(self):
        R._TASKS.max_pending = 1
        self.pending("k-a")
        with mock.patch.object(wb_media_client, "submit_video") as submit:
            status, body = self.json_request(
                "POST", "/v1/videos",
                {"model": "kling-video-v3", "prompt": "海边日落", "seconds": 5},
                {"Authorization": KEY_A})
        self.assertEqual(status, 429)
        self.assertIn("队列已满", body["error"]["message"])
        submit.assert_not_called()

    def test_concurrent_video_posts_submit_only_one(self):
        """并发 1 时第二个请求排队，不会同时提交两条。"""
        entered = threading.Event()
        release = threading.Event()

        def submit(account, body):
            entered.set()
            release.wait(10)
            return {"taskId": "up-1"}

        results = []
        second_done = threading.Event()
        with mock.patch.object(wb_media_client, "submit_video", side_effect=submit):
            def post(done=None):
                results.append(self.json_request(
                    "POST", "/v1/videos",
                    {"model": "kling-video-v3", "prompt": "海边日落", "seconds": 5},
                    {"Authorization": KEY_A}))
                if done is not None:
                    done.set()

            first = threading.Thread(target=post)
            first.start()
            self.assertTrue(entered.wait(10), "第一个请求没有进入提交阶段")
            second = threading.Thread(target=post, args=(second_done,))
            second.start()
            self.assertTrue(second_done.wait(10), "第二个请求没有排队返回")
            release.set()
            first.join(10)
            second.join(10)
        self.assertEqual(len(results), 2)
        hints = [body.get("hint") for _status, body in results if body]
        self.assertEqual(len([hint for hint in hints if hint]), 1)
        self.assertEqual(sum(1 for hint in hints if not hint), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
