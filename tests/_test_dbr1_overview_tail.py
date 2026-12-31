# -*- coding: utf-8 -*-
"""PR #A: /admin/overview 改走 usage 尾部窗口读取（只读指标展示优化）。

    python tests/_test_dbr1_overview_tail.py

钉住判据：
  ① /admin/overview 以 now-6*3600-600 调用 _iter_usage_rows_since 一次，
     绝不触达 _iter_usage_rows_forward；
  ② 边界与 build_overview 实际过滤语义一致：at == start 计入 0 号桶、
     at == now 计入末桶、at > now 与窗外旧行排除；since→start 余量行被尾部
     读到但不进聚合桶；
  ③ 坏 JSON / 坏 utf-8 / 非 dict 行跳过；文件缺失返回空窗口结构不抛异常；
  ④ 同一夹具下 forward 与 since 结果经 build_overview 深度相等（parity）；
  ⑤ 缓存 key/TTL 规则未动：同一 10s 桶二次轮询命中缓存、不重读日志。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *        # noqa: F401,F403
import types
from unittest import mock

P, A = bootstrap()
import qoder_admin as D

declare_suite(__file__, ["qoder_proxy.py", "qoder_admin.py"])

NOW = 1800000300            # 600s 桶内偏移 300s（start-since 余量 = 900s）
SINCE = NOW - 6 * 3600 - 600
END = int(NOW // 600) * 600 + 600
START = END - 36 * 600

ACCOUNTS = [
    types.SimpleNamespace(uid="acct-a", nickname="Account A", group="g1", realm="cn",
                          enabled=True, access_token="FAKE-TOKEN", cooldown_until=0,
                          expires_at=0, ready=lambda: True),
    types.SimpleNamespace(uid="acct-b", nickname="Account B", group="", realm="intl",
                          enabled=True, access_token="FAKE-TOKEN", cooldown_until=0,
                          expires_at=0, ready=lambda: True),
]


class _FakeTime(object):
    def __init__(self, value):
        self.value = float(value)

    def time(self):
        return self.value

    def __getattr__(self, name):
        return getattr(time, name)


class _Pool(object):
    def __init__(self, accounts):
        self.accounts = accounts


def usage_line(at, account="acct-a", tokens=0, error=False, **extra):
    row = {
        "at": at,
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(at)),
        "account": account,
        "total_tokens": tokens,
    }
    if error:
        row["error"] = "failed"
    row.update(extra)
    return json.dumps(row, ensure_ascii=False) + "\n"


def fixture_lines(include_non_dict=False):
    lines = [
        usage_line(SINCE - 3000, "acct-a", 9999),        # 窗外旧行：尾读到哨兵即停，不产出
        usage_line(SINCE - 1, "acct-a", 9999),           # 尾读终止哨兵（< since）
        usage_line(SINCE, "acct-a", 10),                 # since 余量：读到、不聚合
        usage_line(SINCE + 60, "acct-b", 20),            # 余量
        usage_line(START - 1, "acct-a", 30),             # 余量边界：start 前一秒
        usage_line(START, "acct-a", 100),                # 窗口左闭：0 号桶
        usage_line(NOW - 700, "acct-b", 50),             # 34 号桶
        usage_line(NOW - 1300, "acct-a", 7, error=True), # 33 号桶 failed
        usage_line(NOW, "acct-b", 200),                  # 窗口右闭：末桶
        "{broken json\n",                                # 坏 JSON：跳过
        usage_line(NOW + 1, "acct-a", 500),              # 未来行：读到但排除
    ]
    if include_non_dict:
        lines.append("[1, 2, 3]\n")                      # 非 dict：since 跳过
    return lines


CACHE = P._USAGE_REPORT_CACHE


def cache_clear():
    with CACHE._lock:
        CACHE._entries.clear()
        CACHE._pending.clear()
        CACHE._bytes = 0


def cache_snapshot():
    with CACHE._lock:
        return (type(CACHE._entries)(CACHE._entries), CACHE._bytes,
                CACHE._hits, CACHE._misses, CACHE._waits)


def cache_restore(snap):
    with CACHE._lock:
        CACHE._entries = snap[0]
        CACHE._pending = {}
        CACHE._bytes = snap[1]
        CACHE._hits, CACHE._misses, CACHE._waits = snap[2], snap[3], snap[4]


def invoke_overview():
    captured = {}

    def _json(code, obj, extra_headers=None):
        captured["code"] = code
        captured["body"] = obj
        return obj

    h = object.__new__(P.Handler)
    h.path = "/admin/overview"
    h.client_address = ("127.0.0.1", 0)
    h._panel_ok = lambda: True
    h._json = _json
    P.Handler.do_GET(h)
    return captured


tmp = tempfile.mkdtemp(prefix="qd-dbr1-")
orig_log = P.USAGE_LOG
orig_pool = P.POOL
orig_accounts = P.ACCOUNTS_DIR
snap = cache_snapshot()
try:
    P.POOL = _Pool(ACCOUNTS)
    P.ACCOUNTS_DIR = os.path.join(tmp, "accounts")
    os.makedirs(P.ACCOUNTS_DIR, exist_ok=True)

    def write_lines(name, lines):
        path = os.path.join(tmp, name)
        with open(path, "wb") as fh:
            for raw in lines:
                fh.write(raw if isinstance(raw, bytes) else raw.encode("utf-8"))
        return path

    handler_path = write_lines("overview.jsonl", fixture_lines(include_non_dict=True))
    parity_path = write_lines("parity.jsonl", fixture_lines(include_non_dict=False))
    clock = _FakeTime(NOW)

    real_since = P._iter_usage_rows_since
    real_forward = P._iter_usage_rows_forward

    # ---------------- ①②⑤ 端点走 since、边界口径、缓存不改
    P.USAGE_LOG = handler_path
    cache_clear()
    seen = {"calls": [], "rows": 0}

    def _spy_since(since, *a, **k):
        seen["calls"].append(since)
        for item in real_since(since, *a, **k):
            seen["rows"] += 1
            yield item

    fwd = mock.Mock(side_effect=AssertionError("_iter_usage_rows_forward must not be called"))

    def safe_invoke():
        try:
            return invoke_overview()
        except AssertionError as exc:
            return {"code": None, "body": {}, "error": repr(exc)}

    clock.value = float(NOW)
    with mock.patch.object(P, "time", clock), \
         mock.patch.object(P, "_iter_usage_rows_since", _spy_since), \
         mock.patch.object(P, "_iter_usage_rows_forward", fwd):
        r1 = safe_invoke()
        body = r1.get("body") or {}
        traffic = body.get("traffic") or {}
        buckets = traffic.get("buckets") or []
        check("端点返回 200 且 36 个十分钟桶",
              r1.get("code") == 200 and len(buckets) == 36,
              (r1.get("code"), len(buckets)))
        check("以 now-6*3600-600 调用 _iter_usage_rows_since 一次",
              seen["calls"] == [NOW - 6 * 3600 - 600], seen["calls"])
        check("全程不触达 _iter_usage_rows_forward", not fwd.called, fwd.call_count)
        check("窗口内 4 行聚合：3 success + 1 failed，tokens=357",
              traffic.get("success") == 3 and traffic.get("failed") == 1
              and traffic.get("total") == 4 and traffic.get("tokens") == 357
              and traffic.get("success_rate") == 75.0, traffic)
        check("at == start 计入 0 号桶",
              len(buckets) == 36 and buckets[0]["at"] == START
              and buckets[0]["success"] == 1 and buckets[0]["failed"] == 0,
              buckets[0] if buckets else None)
        check("at == now 计入末桶 35（success=1，failed=0）",
              len(buckets) == 36 and buckets[35]["success"] == 1
              and buckets[35]["failed"] == 0, buckets[35] if buckets else None)
        check("窗口内行落桶正确（33 failed / 34 success）",
              len(buckets) == 36 and buckets[33]["failed"] == 1
              and buckets[33]["success"] == 0 and buckets[34]["success"] == 1
              and buckets[34]["failed"] == 0,
              (buckets[33], buckets[34]) if buckets else None)
        check("at > now 未来行与窗外旧行被排除（tokens 未含 500/9999）",
              traffic.get("tokens") == 357 and traffic.get("total") == 4, traffic)
        check("since→start 余量行被尾部读到但不进聚合桶",
              seen["rows"] == 8 and traffic.get("total") == 4,
              (seen["rows"], traffic.get("total")))
        acct_a = next((a for a in body.get("accounts", []) if a["uid"] == "acct-a"), {})
        acct_b = next((a for a in body.get("accounts", []) if a["uid"] == "acct-b"), {})
        b_a = acct_a.get("buckets") or [0] * 36
        b_b = acct_b.get("buckets") or [0] * 36
        check("账号归属只算窗口内行（acct-a: 1 success + 1 failed）",
              acct_a.get("success") == 1 and acct_a.get("failed") == 1
              and acct_a.get("total") == 2 and acct_a.get("tokens") == 107
              and b_a[0] == 1 and b_a[33] == 1, acct_a)
        check("acct-b 桶序列守恒（34/35 各 1）",
              acct_b.get("success") == 2 and acct_b.get("failed") == 0
              and acct_b.get("total") == 2 and acct_b.get("tokens") == 250
              and b_b[34] == 1 and b_b[35] == 1, acct_b)
        check("无未归属行", body.get("unattributed") == 0, body.get("unattributed"))

        r2 = safe_invoke()
        check("同一 10s 桶内二次轮询命中缓存，不再调用迭代器",
              seen["calls"] == [SINCE] and seen["rows"] == 8
              and r2.get("code") == 200
              and (r2.get("body") or {}).get("traffic") == traffic
              and not fwd.called, (seen, r2.get("code")))

        clock.value = float(NOW + 10)
        r3 = safe_invoke()
        check("跨 10s 桶按新 now 重建（since 随 now 前移 10s）",
              len(seen["calls"]) == 2
              and seen["calls"][1] == NOW + 10 - 6 * 3600 - 600
              and r3.get("code") == 200 and not fwd.called, seen["calls"])

    # ---------------- ③ 脏行跳过、文件缺失不抛异常
    dirty_path = write_lines("dirty.jsonl", [
        usage_line(START + 60, "acct-a", 11),
        "{broken json\n",
        b"\xff\xfe not utf8\n",
        b"[1, 2, 3]\n",
        usage_line(NOW - 30, "acct-b", 22),
    ])
    P.USAGE_LOG = dirty_path
    cache_clear()
    clock.value = float(NOW)
    with mock.patch.object(P, "time", clock):
        r = invoke_overview()
    d_body = r.get("body") or {}
    d_traffic = d_body.get("traffic") or {}
    check("坏 JSON / 坏 utf-8 / 非 dict 行跳过，好行仍聚合",
          r.get("code") == 200 and d_traffic.get("success") == 2
          and d_traffic.get("failed") == 0 and d_traffic.get("total") == 2
          and d_traffic.get("tokens") == 33, (r.get("code"), d_traffic))

    P.USAGE_LOG = os.path.join(tmp, "missing-dbr1.jsonl")
    cache_clear()
    clock.value = float(NOW)
    missing_err = None
    try:
        with mock.patch.object(P, "time", clock):
            r = invoke_overview()
    except Exception as exc:
        r = {"code": None, "body": {}}
        missing_err = repr(exc)
    m_body = r.get("body") or {}
    m_traffic = m_body.get("traffic") or {}
    m_window = m_body.get("window") or {}
    check("日志缺失：返回 200 空窗口结构不抛异常",
          missing_err is None and r.get("code") == 200 and m_body.get("ok") is True
          and len(m_traffic.get("buckets") or []) == 36
          and m_traffic.get("total") == 0 and m_traffic.get("success_rate") is None
          and len(m_body.get("accounts") or []) == 2
          and all(a.get("total") == 0 and a.get("success_rate") is None
                  for a in (m_body.get("accounts") or [])),
          (missing_err, r.get("code"), m_traffic))
    check("空窗口 window 结构保持 6h/600s/now",
          m_window.get("minutes") == 360 and m_window.get("bucket_seconds") == 600
          and m_window.get("to") == float(NOW), m_window)

    # ---------------- ④ forward 与 since 经 build_overview 深度相等（parity）
    P.USAGE_LOG = parity_path
    clock.value = float(NOW)
    f_rows = list(real_forward(SINCE))
    s_rows = list(real_since(SINCE))
    ov_f = D.build_overview(f_rows, ACCOUNTS, now=NOW)
    ov_s = D.build_overview(s_rows, ACCOUNTS, now=NOW)
    check("同夹具 forward/since 产出 8 行且 since 恰为逆序",
          len(f_rows) == len(s_rows) == 8 and s_rows == list(reversed(f_rows)),
          (len(f_rows), len(s_rows)))
    check("build_overview(forward) 与 build_overview(since) 深度相等（parity）",
          ov_f == ov_s, (ov_f.get("traffic"), ov_s.get("traffic")))
    check("parity 输出与端点聚合一致（357 tokens / 4 total）",
          ov_s.get("traffic", {}).get("tokens") == 357
          and ov_s.get("traffic", {}).get("total") == 4, ov_s.get("traffic"))

    cache_clear()
    clock.value = float(NOW)
    with mock.patch.object(P, "time", clock):
        r = invoke_overview()
    extra_keys = ("version", "realm", "keys", "models", "routing_rules",
                  "log_dir", "uptime_seconds")
    core = {k: v for k, v in (r.get("body") or {}).items() if k not in extra_keys}
    check("端点 build_overview 核心结果与 parity 输出一致", core == ov_s,
          sorted(set(core) ^ set(ov_s)))
finally:
    P.USAGE_LOG = orig_log
    P.POOL = orig_pool
    P.ACCOUNTS_DIR = orig_accounts
    cache_restore(snap)
    shutil.rmtree(tmp, ignore_errors=True)

finish()
