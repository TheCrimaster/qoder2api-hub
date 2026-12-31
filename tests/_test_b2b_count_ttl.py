# -*- coding: utf-8 -*-
"""PR B2-B: count_usage_rows 静态日志缓存 TTL 60s（指纹 key 不变时复用扫描）。

    python tests/_test_b2b_count_ttl.py

钉住判据：
  ① 静态文件不变：每 5s 轮询一次共 10 轮，_count_usage_rows_uncached 只调用 1 次，
     返回行数逐轮一致（ttl=5 时每轮过期重算 -> 10 次，本套件在 main 上 RED）；
  ② 文件追加：TTL 内（+2s）追加 2 行后立即返回新行数，扫描次数 +1
     （新鲜度由 key 里的 _usage_log_fingerprint 保证，不靠墙钟 TTL）；
  ③ 文件截断重写变短：立即返回新行数，不返回缓存旧值；
  ④ 隔离：USAGE_LOG 指向临时文件，_USAGE_REPORT_CACHE 用独立实例并在 finally 恢复。
"""
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *        # noqa: F401,F403
from unittest import mock

P, A = bootstrap()
declare_suite(__file__, ["qoder_proxy.py"])
import qoder_cache as QC         # noqa: E402

tmp = tempfile.mkdtemp(prefix="qd-b2b-count-ttl-")
orig_log = P.USAGE_LOG
orig_cache = P._USAGE_REPORT_CACHE


def usage_line(realm):
    return json.dumps({"at": 1700000000.0, "model": "Qwen3.8-Flash",
                       "realm": realm, "prompt_tokens": 10,
                       "completion_tokens": 1, "total_tokens": 11},
                      ensure_ascii=False) + "\n"


def write_rows(name, realms):
    path = os.path.join(tmp, name)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for realm in realms:
            fh.write(usage_line(realm))
    return path


def append_rows(path, realms):
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        for realm in realms:
            fh.write(usage_line(realm))


try:
    clock = [1000.0]
    path = write_rows("usage.jsonl", ["cn", "cn", "cn", "intl"])
    with mock.patch.object(P, "USAGE_LOG", path), \
         mock.patch.object(P, "_USAGE_REPORT_CACHE", QC.JsonResultCache()), \
         mock.patch.object(time, "monotonic", lambda: clock[0]), \
         mock.patch.object(P, "_count_usage_rows_uncached",
                           wraps=P._count_usage_rows_uncached) as spy:
        print("[b2b] static file: ten 5s polls keep one scan")
        counts = []
        for _ in range(10):
            clock[0] += 5.0
            counts.append(P.count_usage_rows(realm="cn"))
        check("静态文件 10 轮（每轮 +5s）_count_usage_rows_uncached 只调用 1 次",
              spy.call_count == 1, spy.call_count)
        check("静态文件 10 轮返回计数恒为 3",
              counts == [3] * 10, counts)
        base_calls = spy.call_count

        print("[b2b] append inside TTL is visible immediately")
        append_rows(path, ["cn", "cn"])
        clock[0] += 2.0
        appended = P.count_usage_rows(realm="cn")
        check("TTL 内（+2s）追加 2 行后立即返回新行数 5",
              appended == 5, appended)
        check("追加后指纹 key 变化，重新扫描 1 次",
              spy.call_count == base_calls + 1, (spy.call_count, base_calls))

        print("[b2b] truncate/rewrite shorter is visible immediately")
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(usage_line("cn"))
        clock[0] += 2.0
        truncated = P.count_usage_rows(realm="cn")
        check("截断重写变短后立即返回新行数 1（非缓存旧值 5）",
              truncated == 1, truncated)
        check("截断后重新扫描 1 次",
              spy.call_count == base_calls + 2, (spy.call_count, base_calls))
finally:
    P.USAGE_LOG = orig_log
    P._USAGE_REPORT_CACHE = orig_cache
    shutil.rmtree(tmp, ignore_errors=True)

finish()
