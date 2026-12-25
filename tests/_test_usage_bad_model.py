"""非字符串 model 与坏行：写入归一、读取归一、折叠偏移继续前进。

一条 `"model": {"x": 1}` 的历史行会让所有按模型建键的聚合抛 TypeError；旧实现
因此把折叠偏移永远停在坏行之前，后面的正常行再也进不了统计。这一套同时断言：

  * record_usage / record_error 写入前把非字符串 model 记为 unknown、超长截断，
    后续 current_policy_id 拿到的是归一后的值；
  * 历史日志里的非字符串 model 与超长 model 在快照、窗口、analytics、时间序列、
    recent 里都按 same 规则归一，毒化行之后的正常行照常计入；
  * 非对象的 JSON 行被跳过，折叠偏移仍推进到文件尾；
  * 计价入口对非字符串 model 返回未定价，不抛异常。

不联网：日志与临时目录都在 %TEMP% 下现造。
"""
import io
import json
import os
import shutil
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "app"))

_TMP = tempfile.mkdtemp(prefix="wb-badmodel-")
os.environ["ACCOUNTS_DIR"] = os.path.join(_TMP, "accounts")
os.environ["WB_PROXY_USAGE_DIR"] = os.path.join(_TMP, "usage")
os.environ["WB_USAGE_CACHE"] = "0"
os.makedirs(os.environ["ACCOUNTS_DIR"], exist_ok=True)
os.makedirs(os.environ["WB_PROXY_USAGE_DIR"], exist_ok=True)

import wb_pricing
import wb_proxy as P
import wb_usage as U
import wb_usage_recent as R

P.ACCOUNTS_DIR = os.environ["ACCOUNTS_DIR"]
wb_pricing.set_data_dir(P.USAGE_DIR)
wb_pricing.set_settings_dir(P.ACCOUNTS_DIR)

USAGE_LOG = P.USAGE_LOG
PASS = FAIL = 0


def check(label, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("  [PASS] " + label)
    else:
        FAIL += 1
        print("  [FAIL] " + label + ("  " + str(extra) if extra else ""))


def write_lines(lines):
    with io.open(USAGE_LOG, "w", encoding="utf-8", newline="\n") as fh:
        fh.write("".join(lines))


def append_lines(lines):
    with io.open(USAGE_LOG, "a", encoding="utf-8", newline="\n") as fh:
        fh.write("".join(lines))


def jline(row):
    return json.dumps(row, ensure_ascii=False) + "\n"


def reset_state():
    U._usage_snap_state.clear()
    U._analytics_state.clear()
    U._series_state.clear()
    U._snap_cache.clear()
    U._analytics_cache.clear()
    U._series_cache.clear()
    U._usage_cache_forget()


def usage_row(at, model, total=10):
    return {"at": at, "model": model, "realm": "intl", "outcome": "completed",
            "prompt_tokens": total, "completion_tokens": 0,
            "total_tokens": total, "account": "u1", "key": "k1"}


NOW = time.time()

print("[1] 写入侧：归一与截断，current_policy_id 用归一后的值")
reset_state()
write_lines([])
captured = []
original_policy = wb_pricing.current_policy_id


def _capture(model):
    captured.append(model)
    return None


wb_pricing.current_policy_id = _capture
try:
    row = U.record_usage({"x": 1}, {"prompt_tokens": 1, "completion_tokens": 1,
                                    "total_tokens": 2})
    check("record_usage 把非字符串 model 记成 unknown", row["model"] == "unknown",
          row["model"])
    check("current_policy_id 收到归一后的 model", captured == ["unknown"], captured)
    huge = U.record_usage("m" * 100000, {"prompt_tokens": 1,
                                         "completion_tokens": 1,
                                         "total_tokens": 2})
    check("record_usage 截断超长 model", len(huge["model"]) == 200,
          len(huge["model"]))
    err = U.record_error([1], 429, "boom")
    check("record_error 把非字符串 model 记成 unknown", err["model"] == "unknown",
          err["model"])
    err = U.record_error("m" * 300, 500, "boom")
    check("record_error 同样截断 model", len(err["model"]) == 200,
          len(err["model"]))
finally:
    wb_pricing.current_policy_id = original_policy

print()
print("[2] 读取侧：历史毒化行之后的正常行必须计入")
reset_state()
poison = usage_row(NOW - 3, {"x": 1})
normal_a = usage_row(NOW - 2, "good-model")
write_lines([jline(poison), jline(normal_a)])
snap = U.usage_snapshot(ttl=0)
check("毒化行之后的正常行计入快照", snap["requests"] == 2, snap["requests"])
check("毒化行按 unknown 建桶", snap["by_model"].get("unknown", {}).get("requests") == 1,
      snap["by_model"].get("unknown"))
_snap_state = U._usage_snap_state[U.realm_scope(None, P.CURRENT_REALM)]
check("折叠偏移推进到文件尾",
      _snap_state["offset"] == os.path.getsize(USAGE_LOG),
      (_snap_state["offset"], os.path.getsize(USAGE_LOG)))
append_lines([jline(usage_row(NOW - 1, "good-model"))])
snap = U.usage_snapshot(ttl=0)
check("再追加的行继续被计入", snap["requests"] == 3, snap["requests"])
check("同一模型累计", snap["by_model"]["good-model"]["requests"] == 2,
      snap["by_model"]["good-model"])

reset_state()
long_model = "m" * 100000
write_lines([jline(usage_row(NOW - 3, {"x": 1})),
             jline(usage_row(NOW - 2, long_model)),
             jline(usage_row(NOW - 1, "good-model"))])
snap = U.usage_snapshot(ttl=0)
check("历史超长 model 读侧截断到 200 字符",
      any(len(name) == 200 for name in snap["by_model"]),
      [len(name) for name in snap["by_model"]])

reset_state()
lo = NOW - 10
window = U.usage_snapshot(range="custom", since=lo, until=None, ttl=0)
check("窗口快照计入毒化行之后的行", window["requests"] == 3, window["requests"])

reset_state()
analytics = U.compute_usage_analytics(ttl=0, range="custom", since=lo, until=None)
check("analytics 不因毒化行抛异常",
      analytics["summary"]["window"]["requests"] == 3,
      analytics["summary"]["window"]["requests"])
check("analytics 的模型表含 unknown",
      any(m["model"] == "unknown" for m in analytics["models"]),
      [m["model"] for m in analytics["models"]])

reset_state()
series = U.usage_timeseries(range="custom", since=lo, until=None, ttl=0)
check("时间序列计入毒化行之后的行",
      sum(b["requests"] for b in series["series"]) == 3,
      [b["requests"] for b in series["series"]])

reset_state()
page = R.recent_usage(limit=10)
check("recent 不抛异常且总数正确", page["total"] == 3, page["total"])
check("recent 的 model 都是字符串", all(isinstance(r["model"], str)
                                      for r in page["rows"]),
      [type(r["model"]).__name__ for r in page["rows"]])
check("recent 把毒化行归一成 unknown",
      any(r["model"] == "unknown" for r in page["rows"]),
      [r["model"] for r in page["rows"]])

print()
print("[3] 非对象 JSON 行被跳过，折叠偏移仍到文件尾")
reset_state()
write_lines([jline(usage_row(NOW - 2, "good-model")), "[1, 2, 3]\n",
             jline(usage_row(NOW - 1, "good-model"))])
snap = U.usage_snapshot(ttl=0)
check("非对象行不算请求，但后面的行计入", snap["requests"] == 2, snap["requests"])
_snap_state = U._usage_snap_state[U.realm_scope(None, P.CURRENT_REALM)]
check("非对象行不让偏移停在原处",
      _snap_state["offset"] == os.path.getsize(USAGE_LOG),
      (_snap_state["offset"], os.path.getsize(USAGE_LOG)))

print()
print("[4] 读接口缓存有上限，条目淘汰后 ETag 返回 None")
reset_state()
write_lines([jline(usage_row(NOW - 1, "good-model"))])
first = (NOW - 1000, NOW - 900)
U._snap_cache.clear()
for i in range(40):
    U.usage_snapshot(range="custom", since=first[0] + i, until=first[1] + i,
                     ttl=60)
check("快照缓存条数有上限", len(U._snap_cache) <= U._STATS_CACHE_MAX,
      len(U._snap_cache))
_snap_key = U._usage_snapshot_scope(None, "custom", first[0], first[1])[3]
check("被淘汰的快照条目没有 ETag",
      U.usage_snapshot_etag(None, range="custom", since=first[0],
                            until=first[1]) is None, _snap_key)
check("仍存在的快照条目有 ETag",
      U.usage_snapshot_etag(None, range="custom", since=first[0] + 39,
                            until=first[1] + 39) is not None)

U._series_cache.clear()
for i in range(40):
    U.usage_timeseries(range="custom", since=first[0] + i, until=first[1] + i,
                       ttl=60, bucket_seconds=60)
check("时间序列缓存条数有上限", len(U._series_cache) <= U._STATS_CACHE_MAX,
      len(U._series_cache))
check("被淘汰的时间序列条目没有 ETag",
      U.usage_timeseries_etag(range="custom", since=first[0], until=first[1],
                              bucket_seconds=60) is None)

U._analytics_cache.clear()
for i in range(40):
    U.compute_usage_analytics(ttl=60, range="custom", since=first[0] + i,
                              until=first[1] + i)
check("analytics 缓存条数有上限",
      len(U._analytics_cache) <= U._STATS_CACHE_MAX, len(U._analytics_cache))
check("被淘汰的 analytics 条目没有 ETag",
      U.usage_analytics_etag(range="custom", since=first[0],
                             until=first[1]) is None)
check("明显越界的时间戳被拒绝",
      U._epoch_or_none("6e18") is None
      and U.range_window("custom", "6e18", None) == (None, None))

print()
print("[5] 计价入口对非字符串 model 返回未定价")
cost = wb_pricing.cost_for_row({"model": {"x": 1}, "prompt_tokens": 10,
                                "completion_tokens": 1})
check("cost_for_row 不抛异常且按未定价返回", cost["known"] is False, cost)
check("compute_row 同样不抛异常",
      wb_pricing.compute_row({"model": [1], "prompt_tokens": 10})["known"] is False)
check("policy_ref_at 不抛异常",
      wb_pricing.policy_ref_at(NOW, {"x": 1}) == (None, False))

shutil.rmtree(_TMP, ignore_errors=True)
print()
print("PASS=%d FAIL=%d" % (PASS, FAIL))
sys.exit(1 if FAIL else 0)
