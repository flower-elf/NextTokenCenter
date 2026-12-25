"""旧版 /v1/completions 的协议转换与入口模型校验。

真实网关运行在测试线程里，上游是本地 mock WorkBuddy；不联网也不用真实账号。
覆盖 prompt -> user 消息、text_completion 回程、不支持的参数返回 400、缺 model
时不产生出站请求，以及 Responses 的 text.format 映射。
运行方式：python tests/_test_completions.py
"""
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)

from _isolated_dirs import temp_dir  # noqa: E402
import _lifecycle as life  # noqa: E402  套件共用的空闲端口选择

WORK = temp_dir("completions-")
ACCOUNTS = os.path.join(WORK, "accounts")
os.makedirs(ACCOUNTS, exist_ok=True)
USAGE = os.path.join(WORK, "usage")
os.makedirs(USAGE, exist_ok=True)
os.environ["ACCOUNTS_DIR"] = ACCOUNTS
os.environ["WB_PROXY_USAGE_DIR"] = USAGE
os.environ["HOME"] = WORK
os.environ["USERPROFILE"] = WORK
os.environ["WB_PROXY_KEY"] = "TESTKEY"


def jwt(uid="acct-completions-1"):
    import base64

    def seg(obj):
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode().rstrip("=")

    return seg({"alg": "none", "typ": "JWT"}) + "." + seg(
        {"uid": uid, "exp": int(time.time()) + 86400 * 30}) + ".x"


with open(os.path.join(ACCOUNTS, "acct1.json"), "w", encoding="utf-8") as fh:
    json.dump({
        "uid": "acct-completions-1",
        "accessToken": jwt(),
        "refreshToken": "",
        "expiresAt": int(time.time()) + 86400 * 30,
        "realm": "intl",
        "domain": "www.workbuddy.ai",
        "platform": "CLI",
        "product": "workbuddy",
        "enabled": True,
    }, fh)

UPSTREAM_PORT = life.free_port()
MOCK = {"chunks": [], "requests": []}

CHAT_CHUNKS = [
    {"id": "chatcmpl-c1", "model": "deepseek-v4.1-flash",
     "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]},
    {"id": "chatcmpl-c1", "model": "deepseek-v4.1-flash",
     "choices": [{"index": 0, "delta": {"content": "Hello "}}]},
    {"id": "chatcmpl-c1", "model": "deepseek-v4.1-flash",
     "choices": [{"index": 0, "delta": {"content": "world"}}]},
    {"id": "chatcmpl-c1", "model": "deepseek-v4.1-flash",
     "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
     "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7}},
]


def sse(chunks):
    out = [("data: " + json.dumps(c) + "\n\n").encode("utf-8") for c in chunks]
    out.append(b"data: [DONE]\n\n")
    return b"".join(out)


class MockUpstream(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw.decode("utf-8"))
        except Exception:
            body = {"_raw": raw.decode("utf-8", "replace")}
        MOCK["requests"].append({"path": self.path, "body": body})
        if self.path.endswith("/chat/completions"):
            payload = sse(MOCK["chunks"])
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        payload = b'{"data":{}}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        payload = b'{"data":{}}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


upstream = ThreadingHTTPServer(("127.0.0.1", UPSTREAM_PORT), MockUpstream)
threading.Thread(target=upstream.serve_forever, daemon=True).start()

import wb_identity
import wb_proxy as P
import wb_startup as B

_ENDPOINTS = dict(wb_identity._ENDPOINTS)
for key in list(_ENDPOINTS):
    _ENDPOINTS[key] = ("http://127.0.0.1:%d" % UPSTREAM_PORT, _ENDPOINTS[key][1])
wb_identity._ENDPOINTS.update(_ENDPOINTS)

GATEWAY_PORT = life.free_port()


class Args(object):
    host = "127.0.0.1"
    port = GATEWAY_PORT
    api_key = "TESTKEY"
    system_prompt = "You are a helpful assistant."
    user_agent = None
    usage_dir = USAGE
    accounts_dir = ACCOUNTS
    import_desktop = False
    lan = False
    panel_password = None
    info = None


B._apply_cli_overrides(P, Args())
B._bootstrap_runtime(P, Args())
gateway = ThreadingHTTPServer(("127.0.0.1", GATEWAY_PORT), P.Handler)
threading.Thread(target=gateway.serve_forever, daemon=True).start()

PASS = FAIL = 0


def check(label, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print("  [PASS] %s" % label)
    else:
        FAIL += 1
        print("  [FAIL] %s  %s" % (label, detail))


def request(method, path, body=None, headers=None, timeout=30):
    url = "http://127.0.0.1:%d%s" % (GATEWAY_PORT, path)
    data = None if body is None else (
        body if isinstance(body, bytes) else json.dumps(body).encode("utf-8"))
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def wait_ready():
    for _ in range(60):
        try:
            code, _h, _b = request("GET", "/health", timeout=2)
            if code == 200:
                return True
        except Exception:
            pass
        time.sleep(0.25)
    return False


def usage_rows():
    path = os.path.join(USAGE, "usage.jsonl")
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def data_objects(raw):
    out = []
    for line in raw.decode("utf-8", "replace").splitlines():
        if line.startswith("data: ") and line[6:].strip() != "[DONE]":
            out.append(json.loads(line[6:]))
    return out


try:
    if not wait_ready():
        print("  [FAIL] gateway did not start")
        sys.exit(1)

    print("[1] a prompt string becomes one user message and the reply is text_completion")
    MOCK["chunks"] = CHAT_CHUNKS
    MOCK["requests"] = []
    code, headers, body = request(
        "POST", "/v1/completions",
        {"model": "deepseek-v4.1-flash", "prompt": "hello",
         "max_tokens": 32, "temperature": 0.2, "stop": ["\n"]},
        headers={"x-api-key": "TESTKEY"})
    payload = json.loads(body or b"{}")
    check("200 JSON", code == 200
          and "application/json" in (headers.get("Content-Type") or ""), code)
    check("object is text_completion", payload.get("object") == "text_completion", payload)
    choice = (payload.get("choices") or [{}])[0]
    check("choice carries text/index/logprobs/finish_reason",
          choice.get("text") == "Hello world" and choice.get("index") == 0
          and choice.get("logprobs") is None
          and choice.get("finish_reason") == "stop", choice)
    check("usage is passed through",
          (payload.get("usage") or {}).get("total_tokens") == 7, payload.get("usage"))
    sent = (MOCK["requests"][0].get("body") or {}) if MOCK["requests"] else {}
    check("the upstream saw a user message",
          any(m.get("role") == "user" and m.get("content") == "hello"
              for m in sent.get("messages") or []), sent.get("messages"))
    check("prompt is not forwarded verbatim", "prompt" not in sent, sorted(sent))
    check("common sampling fields are kept",
          sent.get("max_tokens") == 32 and sent.get("temperature") == 0.2
          and sent.get("stop") == ["\n"], sent)

    print()
    print("[2] the streaming reply uses text_completion chunks")
    MOCK["chunks"] = CHAT_CHUNKS
    MOCK["requests"] = []
    code, headers, body = request(
        "POST", "/v1/completions",
        {"model": "deepseek-v4.1-flash", "prompt": "hello", "stream": True},
        headers={"x-api-key": "TESTKEY"})
    check("200 SSE", code == 200
          and "text/event-stream" in (headers.get("Content-Type") or ""),
          (code, headers.get("Content-Type")))
    objects = data_objects(body)
    check("every chunk is text_completion",
          objects and all(o.get("object") == "text_completion" for o in objects),
          [o.get("object") for o in objects])
    text = "".join(ch.get("text") or "" for o in objects for ch in o.get("choices") or [])
    check("text deltas combine", text == "Hello world", text)
    finishes = [ch.get("finish_reason") for o in objects
                for ch in o.get("choices") or [] if ch.get("finish_reason")]
    check("finish_reason is forwarded", finishes == ["stop"], finishes)
    check("the usage chunk survives",
          any((o.get("usage") or {}).get("total_tokens") == 7 for o in objects), objects)
    check("the stream ends with [DONE]",
          body.rstrip().endswith(b"data: [DONE]"), body[-80:])
    check("no chat.completion leaks into the stream",
          b"chat.completion" not in body, body[:200])

    print()
    print("[3] unsupported legacy parameters answer 400 without an upstream call")
    MOCK["requests"] = []
    rows_before = len(usage_rows())
    for label, extra in (
        ("suffix", {"suffix": "tail"}),
        ("echo", {"echo": True}),
        ("logprobs", {"logprobs": 1}),
        ("best_of", {"best_of": 2}),
        ("multiple completions", {"n": 2}),
        ("multiple prompts", {"prompt": ["a", "b"]}),
        ("token array prompt", {"prompt": [1, 2, 3]}),
        ("prompt is not a string", {"prompt": 42}),
        ("missing prompt", {}),
    ):
        body = {"model": "deepseek-v4.1-flash"}
        body.update(extra)
        code, _h, raw = request("POST", "/v1/completions", body,
                                headers={"x-api-key": "TESTKEY"})
        payload = json.loads(raw or b"{}")
        check("%s -> 400 invalid_request_error" % label,
              code == 400
              and (payload.get("error") or {}).get("type") == "invalid_request_error",
              (code, payload))
    check("none of the refused requests reached the upstream", not MOCK["requests"],
          MOCK["requests"])
    check("refused requests wrote no usage rows", len(usage_rows()) == rows_before,
          len(usage_rows()) - rows_before)

    print()
    print("[4] a missing or non-string model answers 400 before any slot or upstream call")
    MOCK["requests"] = []
    rows_before = len(usage_rows())
    cases = (
        ("chat missing model", "/v1/chat/completions",
         {"messages": [{"role": "user", "content": "hi"}]}),
        ("chat non-string model", "/v1/chat/completions",
         {"model": {"x": 1}, "messages": [{"role": "user", "content": "hi"}]}),
        ("chat blank model", "/v1/chat/completions",
         {"model": "   ", "messages": [{"role": "user", "content": "hi"}]}),
        ("completions missing model", "/v1/completions", {"prompt": "hi"}),
        ("responses missing model", "/v1/responses", {"input": "hi"}),
        ("responses non-string model", "/v1/responses",
         {"model": [1], "input": "hi"}),
    )
    for label, path, payload in cases:
        code, _h, raw = request("POST", path, payload,
                                headers={"x-api-key": "TESTKEY"})
        reply = json.loads(raw or b"{}")
        error = reply.get("error") or {}
        check("%s -> 400 model is required" % label,
              code == 400 and error.get("message") == "model is required"
              and error.get("type") == "invalid_request_error", (code, reply))
    check("no model-less request reached the upstream", not MOCK["requests"],
          MOCK["requests"])
    check("no 429/503 usage row was recorded for them",
          len(usage_rows()) == rows_before, len(usage_rows()) - rows_before)

    print()
    print("[5] Responses text.format becomes response_format")
    MOCK["chunks"] = CHAT_CHUNKS
    MOCK["requests"] = []
    code, _h, body = request(
        "POST", "/v1/responses",
        {"model": "deepseek-v4.1-flash", "input": "give me json",
         "text": {"format": {"type": "json_schema", "name": "answer",
                             "schema": {"type": "object",
                                        "properties": {"a": {"type": "string"}}},
                             "strict": True}}},
        headers={"x-api-key": "TESTKEY"})
    check("json_schema request succeeds", code == 200, (code, body[:200]))
    sent = (MOCK["requests"][0].get("body") or {}) if MOCK["requests"] else {}
    check("upstream receives response_format json_schema",
          sent.get("response_format") == {
              "type": "json_schema",
              "json_schema": {"name": "answer",
                              "schema": {"type": "object",
                                         "properties": {"a": {"type": "string"}}},
                              "strict": True}}, sent.get("response_format"))
    MOCK["requests"] = []
    code, _h, body = request(
        "POST", "/v1/responses",
        {"model": "deepseek-v4.1-flash", "input": "plain text",
         "text": {"format": {"type": "text"}}},
        headers={"x-api-key": "TESTKEY"})
    sent = (MOCK["requests"][0].get("body") or {}) if MOCK["requests"] else {}
    check("text format adds no response_format", code == 200
          and "response_format" not in sent, (code, sent.get("response_format")))
    MOCK["requests"] = []
    code, _h, body = request(
        "POST", "/v1/responses",
        {"model": "deepseek-v4.1-flash", "input": "x",
         "text": {"format": {"type": "json_schema_unknown"}}},
        headers={"x-api-key": "TESTKEY"})
    payload = json.loads(body or b"{}")
    check("an unknown format type answers 400",
          code == 400
          and (payload.get("error") or {}).get("type") == "invalid_request_error",
          (code, payload))
    check("the refused format request never reached the upstream",
          not MOCK["requests"], MOCK["requests"])

    print()
    print("[6] the gateway still reports its result")
    if FAIL:
        print("  %d passed, %d failed" % (PASS, FAIL))
        sys.exit(1)
    print("  %d passed" % PASS)
finally:
    gateway.shutdown()
    gateway.server_close()
    upstream.shutdown()
    upstream.server_close()
