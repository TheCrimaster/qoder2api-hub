# -*- coding: utf-8 -*-
"""PR #B: /usage/remaining 改走 usage 尾部窗口读取（只读指标展示修正）。

    python tests/_test_q2_usage_remaining_tail.py

钉住判据：
  ① 以 at 字段判定近 24h 窗口：窗口内累计、窗口外排除，days_left 计算正确；
  ② error 行跳过；billable=False 仍按既有口径计入；
  ③ 坏 JSON / 坏 utf-8 / 非 dict / 坏 credit、total_tokens 类型行只丢该行，
     后续行仍正常累计；
  ④ 日志文件不存在时返回全 0 rows 不抛异常；
  ⑤ 不再全文件顺序扫描：_iter_usage_rows_since 被以 now-86400 调用，
     10 万条 48h 前旧行 + 末尾少量新行时只解析尾部少量行（确定性计数）。
"""
import json
import os
import shutil
import sys
import tempfile
import time
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *        # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, ["qoder_proxy.py"])

tmp = tempfile.mkdtemp(prefix="qd-remaining-")
orig_log = P.USAGE_LOG
orig_pool = P.POOL
UID = "acct-1234567890"
KEY = UID[:8]


class _Acc(object):
    def __init__(self, uid=UID, nickname="acct-A", realm="cn", remain=100.0):
        self.uid = uid
        self.nickname = nickname
        self.realm = realm
        self.credits = {"remain": remain}


class _Pool(object):
    def __init__(self, accounts):
        self.accounts = accounts


P.POOL = _Pool([_Acc()])


def invoke_remaining():
    captured = {}

    def _json(code, obj, extra_headers=None):
        captured["code"] = code
        captured["body"] = obj
        return obj

    h = object.__new__(P.Handler)
    h.path = "/usage/remaining"
    h.client_address = ("127.0.0.1", 0)
    h._panel_ok = lambda: True
    h._authorized = lambda: True
    h._json = _json
    P.Handler.do_GET(h)
    return captured


def write_lines(name, lines):
    path = os.path.join(tmp, name)
    with open(path, "wb") as fh:
        for raw in lines:
            fh.write(raw if isinstance(raw, bytes) else raw.encode("utf-8"))
    P.USAGE_LOG = path
    return path


def usage_line(at, credit=0.0, tokens=0, account=UID, **extra):
    row = {
        "at": at,
        "iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(at)),
        "account": account,
        "credit": credit,
        "total_tokens": tokens,
    }
    row.update(extra)
    return json.dumps(row, ensure_ascii=False) + "\n"


try:
    t = time.time()

    # ① 24h 内外 + 只有 at 时间键
    write_lines("window.jsonl", [
        usage_line(t - 25 * 3600, credit=99.0, tokens=9999),   # 24h 外，须排除
        usage_line(t - 23 * 3600, credit=4.0, tokens=400),
        usage_line(t - 3600, credit=1.0, tokens=100),
    ])
    r = invoke_remaining()
    body = r["body"]
    row = body["rows"][0]
    check("端点返回 200/ok/window_hours=24",
          r["code"] == 200 and body.get("ok") is True
          and body.get("window_hours") == 24,
          (r["code"], body.get("ok"), body.get("window_hours")))
    check("24h 内 credit 累加、24h 外排除（at 字段）",
          row["used_24h_credit"] == 5.0, row)
    check("24h 内 tokens 累加、24h 外排除",
          row["used_24h_tokens"] == 500, row)
    check("days_left = remain / 24h credit = 20.0",
          row["days_left"] == 20.0, row)

    # ② error 行跳过，billable=False 仍计入（既有口径）
    write_lines("semantics.jsonl", [
        usage_line(t - 7200, credit=2.0, tokens=200, billable=True),
        usage_line(t - 3600, credit=50.0, tokens=9999, error=True, status=500),
        usage_line(t - 1800, credit=1.5, tokens=150, billable=False),
    ])
    row = invoke_remaining()["body"]["rows"][0]
    check("error 行被跳过（credit/tokens 不累计）",
          row["used_24h_credit"] == 3.5 and row["used_24h_tokens"] == 350, row)
    check("billable=False 行仍按既有口径计入",
          row["used_24h_credit"] == 3.5, row)
    check("days_left 按累计 credit 折算",
          row["days_left"] == round(100.0 / 3.5, 1), row)

    # ③ 坏行逐行容错：坏 JSON / 坏 utf-8 / 非 dict / 坏类型只丢该行
    bad_credit = json.dumps({"at": t - 120, "account": UID, "credit": "bad",
                             "total_tokens": 999}) + "\n"
    bad_tokens = json.dumps({"at": t - 60, "account": UID, "credit": 88.0,
                             "total_tokens": "oops"}) + "\n"
    write_lines("dirty.jsonl", [
        usage_line(t - 300, credit=1.0, tokens=10),
        "{broken json\n",
        usage_line(t - 240, credit=2.0, tokens=20),
        b"\xff\xfe not utf8\n",
        b"[1, 2, 3]\n",
        usage_line(t - 180, credit=3.0, tokens=30),
        bad_credit,
        usage_line(t - 150, credit=4.0, tokens=40),
        bad_tokens,
        json.dumps({"at": t - 90, "account": 12345, "credit": 77.0,
                    "total_tokens": 777}) + "\n",
    ])
    r = invoke_remaining()
    row = r["body"]["rows"][0]
    check("坏行只丢自身，后续与之前的好行都累计",
          row["used_24h_credit"] == 10.0 and row["used_24h_tokens"] == 100, row)

    # ④ 文件不存在：全 0 rows，不抛异常
    P.USAGE_LOG = os.path.join(tmp, "missing-q2.jsonl")
    r = invoke_remaining()
    row = r["body"]["rows"][0]
    check("日志不存在仍返回 200 且全 0 rows",
          r["code"] == 200 and r["body"]["ok"] is True
          and row["used_24h_credit"] == 0 and row["used_24h_tokens"] == 0
          and row["days_left"] is None,
          (r["code"], row))

    # ⑤ 不再全文件扫描：spy _iter_usage_rows_since 参数 + 大文件解析计数
    write_lines("spy.jsonl", [usage_line(t - 3600, credit=1.0, tokens=10)])
    seen = {}
    real_iter = P._iter_usage_rows_since

    def _spy(since, *a, **k):
        seen["since"] = since
        n = 0
        for item in real_iter(since, *a, **k):
            n += 1
            yield item
        seen["rows"] = n

    with mock.patch.object(P, "_iter_usage_rows_since", _spy):
        t0 = time.time()
        r = invoke_remaining()
        t1 = time.time()
    check("使用尾部窗口迭代器 _iter_usage_rows_since(now-86400)",
          "since" in seen and abs(seen["since"] - (t0 - 86400)) < 2.0
          and t1 - t0 < 5.0, seen)
    check("尾部迭代器只产出窗口内 1 行", seen.get("rows") == 1, seen)
    check("spy 下响应仍累计",
          r["body"]["rows"][0]["used_24h_credit"] == 1.0, r["body"]["rows"][0])

    old_row = json.dumps({
        "at": t - 48 * 3600, "account": UID, "credit": 5.0,
        "total_tokens": 50}) + "\n"
    big_path = os.path.join(tmp, "big-100k.jsonl")
    with open(big_path, "wb") as fh:
        block = old_row.encode("utf-8") * 10000
        for _ in range(10):
            fh.write(block)
        for line in (
                usage_line(t - 120, credit=0.5, tokens=100),
                usage_line(t - 60, credit=0.5, tokens=100),
                usage_line(t - 30, credit=0.5, tokens=100)):
            fh.write(line.encode("utf-8"))
    check("大文件夹具 >= 8MB", os.path.getsize(big_path) >= 8 * 1024 * 1024,
          os.path.getsize(big_path))
    P.USAGE_LOG = big_path
    parse_count = {"loads": 0}
    real_json = P.json

    class _CountingJson(object):
        def __getattr__(self, name):
            return getattr(real_json, name)

        def loads(self, s, *a, **k):
            parse_count["loads"] += 1
            return real_json.loads(s, *a, **k)

    with mock.patch.object(P, "json", _CountingJson()):
        r = invoke_remaining()
    row = r["body"]["rows"][0]
    check("10 万旧行+尾部 3 新行：只解析尾部少量行（远低于 100003）",
          parse_count["loads"] <= 10, parse_count["loads"])
    check("大日志仍正确累计尾部 3 行",
          row["used_24h_credit"] == 1.5 and row["used_24h_tokens"] == 300, row)
finally:
    P.USAGE_LOG = orig_log
    P.POOL = orig_pool
    shutil.rmtree(tmp, ignore_errors=True)

finish()
