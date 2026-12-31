# -*- coding: utf-8 -*-
"""B2-A: usage_by_account / usage_by_key 按 USAGE_LOG 指纹命中缓存（对称测试）。

    python tests/_test_byacct_fp_cache.py

判据：
  - 文件不变 → 复用缓存（不再按 10s 墙钟过期重扫）；
  - 追加 / 截断 / os.replace → 立即失效（无旧值残留）；
  - ttl=0 → 强制 bypass 读缓存，算完后仍能写回供后续正常命中；
  - 不同窗口 (lo, hi) 互不串扰，缓存键仍是 (lo, hi)、每 key 单槽；
  - build 期间文件被追加 → 不写脏槽，下一次调用重算并反映最终内容。
"""
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, ["qoder_proxy.py"])

print("[byacct-fp-cache] by-account / by-key 按 USAGE_LOG 指纹命中缓存")

_TARGETS = (
    ("by_account", P.usage_by_account, "_usage_by_account_uncached", "_byacct_cache"),
    ("by_key", P.usage_by_key, "_usage_by_key_uncached", "_bykey_cache"),
)


def _row(at, owner, tokens, model="M1"):
    return {
        "at": at, "iso": "2026-01-01T00:00:00", "model": model,
        "account": owner, "key_id": "k-%s" % owner,
        "prompt_tokens": tokens, "completion_tokens": 0,
        "total_tokens": tokens, "credit": 1.0,
    }


def _write_log(path, rows):
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def _append_log(path, rows):
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def _tokens(data):
    return sum(int(b.get("total_tokens") or 0) for b in data)


def _requests(data):
    return sum(int(b.get("requests") or 0) for b in data)


class _Sandbox(object):
    """临时 USAGE_LOG + 临时替换缓存 dict（finally 恢复），不碰生产状态。"""

    def __init__(self, wrapper, uncached_name, cache_attr):
        self.wrapper = wrapper
        self.uncached_name = uncached_name
        self.cache_attr = cache_attr
        self.dir = tempfile.mkdtemp(prefix="qd-fpcache-")
        self.log = os.path.join(self.dir, "usage.jsonl")
        self.calls = {"n": 0}
        self.cache = None
        self._orig_log = None
        self._orig_cache = None
        self._orig_uncached = None

    def __enter__(self):
        self._orig_log = P.USAGE_LOG
        self._orig_cache = getattr(P, self.cache_attr)
        self._orig_uncached = getattr(P, self.uncached_name)
        P.USAGE_LOG = self.log
        setattr(P, self.cache_attr, {})
        self.cache = getattr(P, self.cache_attr)
        return self

    def __exit__(self, *exc):
        P.USAGE_LOG = self._orig_log
        setattr(P, self.cache_attr, self._orig_cache)
        shutil.rmtree(self.dir, ignore_errors=True)
        return False

    def patch_counter(self):
        def spy(*args, **kwargs):
            self.calls["n"] += 1
            return self._orig_uncached(*args, **kwargs)
        return mock.patch.object(P, self.uncached_name, spy)

    def patch_dirty(self, append_row):
        def spy(*args, **kwargs):
            self.calls["n"] += 1
            data = self._orig_uncached(*args, **kwargs)
            _append_log(self.log, [append_row])
            return data
        return mock.patch.object(P, self.uncached_name, spy)


def _test_static_reuse(label, wrapper, uncached_name, cache_attr):
    with _Sandbox(wrapper, uncached_name, cache_attr) as sb:
        _write_log(sb.log, [_row(100, "u1", 100), _row(200, "u2", 50)])
        clock = [10000.0]
        results = []
        with sb.patch_counter():
            for _ in range(10):
                with mock.patch.object(time, "time", lambda: clock[0]):
                    results.append(wrapper())
                clock[0] += 15.0
        check("%s: 静态文件不变 + 时钟每轮 +15s → _uncached 只调用 1 次" % label,
              sb.calls["n"] == 1, sb.calls["n"])
        check("%s: 10 轮返回值一致且聚合正确（150 tokens / 2 请求）" % label,
              all(r == results[0] for r in results)
              and _tokens(results[0]) == 150 and _requests(results[0]) == 2,
              (_tokens(results[0]), _requests(results[0])))
        slot = sb.cache.get((None, None))
        check("%s: 每个 key 单槽，槽内 (stamp, data) 的 stamp 即当前文件指纹" % label,
              len(sb.cache) == 1 and slot is not None
              and slot[0] == tuple(P._usage_log_fingerprint()),
              (list(sb.cache.keys()), slot[0] if slot else None))


def _test_file_changes(label, wrapper, uncached_name, cache_attr):
    with _Sandbox(wrapper, uncached_name, cache_attr) as sb:
        _write_log(sb.log, [_row(100, "u1", 100)])
        clock = [10000.0]
        with sb.patch_counter():
            with mock.patch.object(time, "time", lambda: clock[0]):
                r0 = wrapper()
            check("%s: 首轮基线 100 tokens / 1 请求" % label,
                  _tokens(r0) == 100 and _requests(r0) == 1,
                  (_tokens(r0), _requests(r0)))

            clock[0] += 2.0
            _append_log(sb.log, [_row(100, "u1", 10), _row(100, "u2", 20)])
            with mock.patch.object(time, "time", lambda: clock[0]):
                r1 = wrapper()
            check("%s: 追加 2 行后立即反映（时钟仅 +2s；130 tokens / 3 请求）" % label,
                  _tokens(r1) == 130 and _requests(r1) == 3 and sb.calls["n"] == 2,
                  (_tokens(r1), _requests(r1), sb.calls["n"]))

            clock[0] += 2.0
            _write_log(sb.log, [_row(100, "u1", 5)])
            with mock.patch.object(time, "time", lambda: clock[0]):
                r2 = wrapper()
            check("%s: truncate 重写为更短文件后立即反映（5 tokens / 1 请求）" % label,
                  _tokens(r2) == 5 and _requests(r2) == 1 and sb.calls["n"] == 3,
                  (_tokens(r2), _requests(r2), sb.calls["n"]))

            clock[0] += 2.0
            new_path = sb.log + ".new"
            _write_log(new_path, [_row(100, "u3", 7), _row(200, "u3", 8)])
            os.replace(new_path, sb.log)
            with mock.patch.object(time, "time", lambda: clock[0]):
                r3 = wrapper()
            check("%s: os.replace 新文件后立即反映（15 tokens / 2 请求）" % label,
                  _tokens(r3) == 15 and _requests(r3) == 2 and sb.calls["n"] == 4,
                  (_tokens(r3), _requests(r3), sb.calls["n"]))


def _test_ttl_zero(label, wrapper, uncached_name, cache_attr):
    with _Sandbox(wrapper, uncached_name, cache_attr) as sb:
        _write_log(sb.log, [_row(100, "u1", 100)])
        clock = [10000.0]
        with sb.patch_counter():
            with mock.patch.object(time, "time", lambda: clock[0]):
                r0 = wrapper()
            check("%s: 正常首轮调用 1 次" % label,
                  sb.calls["n"] == 1 and _tokens(r0) == 100,
                  (sb.calls["n"], _tokens(r0)))
            with mock.patch.object(time, "time", lambda: clock[0]):
                r1 = wrapper(ttl=0)
            check("%s: ttl=0 第一次强制重算（调用 +1）" % label,
                  sb.calls["n"] == 2 and _tokens(r1) == 100,
                  (sb.calls["n"], _tokens(r1)))
            with mock.patch.object(time, "time", lambda: clock[0]):
                r2 = wrapper(ttl=0)
            check("%s: ttl=0 第二次即使文件未变也强制重算（调用 +1）" % label,
                  sb.calls["n"] == 3 and _tokens(r2) == 100,
                  (sb.calls["n"], _tokens(r2)))
            with mock.patch.object(time, "time", lambda: clock[0]):
                r3 = wrapper(ttl=10)
            check("%s: ttl=0 算完后下一次 ttl=10 正常命中正确值（不再重算）" % label,
                  sb.calls["n"] == 3 and r3 == r2 and _tokens(r3) == 100,
                  (sb.calls["n"], r3))


def _test_windows(label, wrapper, uncached_name, cache_attr):
    with _Sandbox(wrapper, uncached_name, cache_attr) as sb:
        _write_log(sb.log, [_row(100, "u1", 100), _row(200, "u2", 200)])
        clock = [10000.0]
        with sb.patch_counter():
            with mock.patch.object(time, "time", lambda: clock[0]):
                a1 = wrapper(range="custom", since=50, until=150)
            clock[0] += 1.0
            with mock.patch.object(time, "time", lambda: clock[0]):
                a2 = wrapper(range="custom", since=50, until=150)
            clock[0] += 1.0
            with mock.patch.object(time, "time", lambda: clock[0]):
                b1 = wrapper()
            clock[0] += 1.0
            with mock.patch.object(time, "time", lambda: clock[0]):
                b2 = wrapper()
        check("%s: 窗口 A 只含 at=100 行（100 tokens / 1 请求）且重复命中" % label,
              _tokens(a1) == 100 and _requests(a1) == 1 and a1 == a2,
              (_tokens(a1), _requests(a1)))
        check("%s: 全量窗口含两行（300 tokens / 2 请求）且重复命中" % label,
              _tokens(b1) == 300 and _requests(b1) == 2 and b1 == b2,
              (_tokens(b1), _requests(b1)))
        check("%s: 不同窗口不串扰（每窗口各算 1 次，缓存键仍是 (lo, hi)）" % label,
              sb.calls["n"] == 2
              and set(sb.cache.keys()) == {(50.0, 150.0), (None, None)},
              (sb.calls["n"], list(sb.cache.keys())))


def _test_dirty_append_during_build(label, wrapper, uncached_name, cache_attr):
    with _Sandbox(wrapper, uncached_name, cache_attr) as sb:
        _write_log(sb.log, [_row(100, "u1", 100)])
        clock = [10000.0]
        new_row = _row(100, "u2", 40)
        with sb.patch_dirty(new_row):
            with mock.patch.object(time, "time", lambda: clock[0]):
                first = wrapper()
        check("%s: build 期间追加时首次返回值仍是计算时刻的 100 tokens" % label,
              _tokens(first) == 100 and _requests(first) == 1
              and sb.calls["n"] == 1,
              (_tokens(first), _requests(first), sb.calls["n"]))
        check("%s: 指纹复核失败 → 槽位不得写入脏条目" % label,
              (None, None) not in sb.cache, sb.cache.get((None, None)))
        clock[0] += 1.0
        with sb.patch_counter():
            with mock.patch.object(time, "time", lambda: clock[0]):
                second = wrapper()
            clock[0] += 1.0
            with mock.patch.object(time, "time", lambda: clock[0]):
                third = wrapper()
        check("%s: 下一次正常调用重算并包含最终追加行（140 tokens / 2 请求）" % label,
              _tokens(second) == 140 and _requests(second) == 2,
              (_tokens(second), _requests(second)))
        check("%s: 重算次数正确（首次脏算 + 一次重算 = 2，第三次命中不再算）" % label,
              sb.calls["n"] == 2 and third == second,
              (sb.calls["n"], third == second))


def _run_all(label, wrapper, uncached_name, cache_attr):
    _test_static_reuse(label, wrapper, uncached_name, cache_attr)
    _test_file_changes(label, wrapper, uncached_name, cache_attr)
    _test_ttl_zero(label, wrapper, uncached_name, cache_attr)
    _test_windows(label, wrapper, uncached_name, cache_attr)
    _test_dirty_append_during_build(label, wrapper, uncached_name, cache_attr)


for _label, _wrapper, _uncached_name, _cache_attr in _TARGETS:
    _run_all(_label, _wrapper, _uncached_name, _cache_attr)

finish()
