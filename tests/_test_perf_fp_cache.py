# -*- coding: utf-8 -*-
"""perf_stats 按 USAGE_LOG 指纹 + TTL(OR) 命中缓存 与 inner_errors 现取。

    python tests/_test_perf_fp_cache.py

判据：
  a) 静态日志 + 假时钟 10 轮（每轮 +5s，共 50s）→ _perf_stats_uncached 只调用 1 次；
  b) 超 TTL 指纹不变仍命中，但 inner_errors 必须现取（不陈旧、不改缓存原 data）；
  c) 追加后：TTL 内（+2s）按 OR 仍命中旧缓存（与原 10s TTL 一致），
     超过 TTL（+11s）下一次轮询立即包含新追加行；
  d) 活跃期重算次数上限不回退：每 2s 追加 / 每 5s 轮询 60s ≤6 次；
     每 8s 追加 / 每 5s 轮询 60s ≤6 次；
  e) 不同 sample/realm/range 的 key 互不串扰；
  f) ttl<=0 强制 bypass（与原 (now-hit_at) < ttl 语义一致）；
  g) 日志缺失/空文件不抛异常。
全程临时目录 + 独立缓存 dict，不读真实用户日志。
"""
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *  # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, ["qoder_proxy.py"])

print("[perf-fp-cache] perf_stats OR 指纹/TTL 缓存")

KEY = (5000, "cn", None, None)


def _row(at=100, model="M1", realm="cn", **extra):
    row = {
        "at": at, "iso": "2026-01-01T00:00:00", "model": model,
        "realm": realm, "account": "acct-1", "elapsed_ms": 100,
        "ttft_ms": 50, "gen_ms": 40, "total_tokens": 10,
    }
    row.update(extra)
    return row


def _write_log(path, rows):
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


def _append_log(path, rows):
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        for r in rows:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")


class _Sandbox(object):
    """临时 USAGE_LOG + 独立 _perf_cache（finally 恢复），不碰生产状态。"""

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="qd-perffp-")
        self.log = os.path.join(self.dir, "usage.jsonl")
        self.calls = {"n": 0}
        self.clock = [10000.0]
        self._orig_log = None
        self._orig_cache = None
        self._orig_uncached = None

    def __enter__(self):
        self._orig_log = P.USAGE_LOG
        self._orig_cache = P._perf_cache
        self._orig_uncached = P._perf_stats_uncached
        P.USAGE_LOG = self.log
        P._perf_cache = {}
        return self

    def __exit__(self, *exc):
        P.USAGE_LOG = self._orig_log
        P._perf_cache = self._orig_cache
        P._perf_stats_uncached = self._orig_uncached
        shutil.rmtree(self.dir, ignore_errors=True)
        return False

    def spy(self):
        def _spy(*args, **kwargs):
            self.calls["n"] += 1
            return self._orig_uncached(*args, **kwargs)
        return mock.patch.object(P, "_perf_stats_uncached", _spy)

    def call(self, **kwargs):
        kwargs.setdefault("sample", 5000)
        kwargs.setdefault("realm", "cn")
        with mock.patch.object(time, "time", lambda: self.clock[0]):
            return P.perf_stats(**kwargs)


# ---------------------------------------------------------------- a) 静态 10 轮
with _Sandbox() as sb:
    _write_log(sb.log, [_row(100, model="M1"), _row(200, model="M2")])
    with sb.spy():
        results = []
        for i in range(10):
            sb.clock[0] = 10000.0 + i * 5.0
            results.append(sb.call())
    check("a) 静态日志 10 轮（每轮 clock +5s，共 50s）→ _perf_stats_uncached 只调用 1 次",
          sb.calls["n"] == 1, sb.calls["n"])
    check("a) 10 轮结果一致且含 inner_errors",
          all(r == results[0] for r in results)
          and all("inner_errors" in r for r in results),
          [r.get("sampled") for r in results])
    slot = P._perf_cache.get(KEY)
    check("a) 单槽三元组 (at, stamp, data)，stamp 为当前文件指纹",
          slot is not None and len(slot) == 3
          and slot[1] == P._usage_log_fingerprint()
          and slot[2].get("sampled") == 2,
          (list(P._perf_cache.keys()), None if slot is None else len(slot)))

# ---------------------------------------------------------------- b) inner_errors 现取
with _Sandbox() as sb:
    _write_log(sb.log, [_row(100)])
    with sb.spy():
        sb.clock[0] = 10000.0
        r0 = sb.call()
        fresh = {"total": 424242, "kinds": {"probe": 7}, "warned": ["probe"]}
        sb.clock[0] = 10011.0  # 超 TTL，但文件指纹未变
        with mock.patch.object(P, "inner_error_snapshot", lambda: dict(fresh)):
            r1 = sb.call()
    check("b) 超 TTL 指纹不变仍命中（重建次数保持 1）",
          sb.calls["n"] == 1, sb.calls["n"])
    check("b) 命中时 inner_errors 现取新值（不陈旧）",
          r1.get("inner_errors") == fresh
          and r0.get("inner_errors") != fresh,
          (r0.get("inner_errors"), r1.get("inner_errors")))
    slot = P._perf_cache.get(KEY)
    slot_data = slot[2] if (slot is not None and len(slot) == 3) else None
    check("b) 缓存原 data 未被改动（顶层浅拷贝隔离）",
          slot_data is not None and r1 is not slot_data
          and slot_data.get("inner_errors") != fresh,
          (None if slot_data is None else slot_data.get("inner_errors")))
    check("b) 其余字段仍来自缓存（sampled=1）",
          r1.get("sampled") == 1 and r0.get("sampled") == 1,
          (r0.get("sampled"), r1.get("sampled")))

# ---------------------------------------------------------------- c) 追加：TTL 内命中 / 超 TTL 立即反映
with _Sandbox() as sb:
    _write_log(sb.log, [_row(100)])
    with sb.spy():
        sb.clock[0] = 10000.0
        r0 = sb.call()
        sb.clock[0] = 10002.0
        _append_log(sb.log, [_row(200)])
        r1 = sb.call()
    check("c) 同 TTL 内追加（clock +2s）：OR 第二项 True 仍命中旧缓存（sampled=1，不重扫）",
          r0.get("sampled") == 1 and r1.get("sampled") == 1
          and sb.calls["n"] == 1,
          (r0.get("sampled"), r1.get("sampled"), sb.calls["n"]))
    with sb.spy():
        sb.clock[0] = 10011.0
        r2 = sb.call()
    check("c) 超过 TTL（clock +11s）下一次轮询立即包含追加行（sampled=2，累计重建 2 次）",
          r2.get("sampled") == 2 and sb.calls["n"] == 2,
          (r2.get("sampled"), sb.calls["n"]))
    check("c) 重建后槽内 stamp 已更新为新指纹，且结果可与直算对照",
          P._perf_cache[KEY][1] == P._usage_log_fingerprint()
          and r2.get("sampled") == P._perf_stats_uncached(5000, "cn").get("sampled"),
          (P._perf_cache[KEY][1], P._usage_log_fingerprint()))


# ---------------------------------------------------------------- d) 活跃期重算上限
def _simulate_active(sb, append_every, duration=60):
    """t=1..duration：每 append_every 秒追加 1 行；每 5s 轮询一次（共 12 次）。"""
    polls = 0
    with sb.spy():
        for sec in range(1, duration + 1):
            if sec % append_every == 0:
                _append_log(sb.log, [_row(1000 + sec)])
            if sec % 5 == 0:
                sb.clock[0] = 10000.0 + sec
                sb.call()
                polls += 1
    return polls


with _Sandbox() as sb:
    _write_log(sb.log, [_row(100)])
    polls = _simulate_active(sb, 2)
    check("d) 每 2s 追加 1 行 / 每 5s 轮询 60s（12 次轮询）→ 重算 ≤6 次",
          polls == 12 and sb.calls["n"] <= 6,
          (polls, sb.calls["n"]))
    check("d) 每 2s 追加场景重算次数 = %d（与 10s TTL 上限一致）" % sb.calls["n"],
          sb.calls["n"] == 6, sb.calls["n"])

with _Sandbox() as sb:
    _write_log(sb.log, [_row(100)])
    polls = _simulate_active(sb, 8)
    check("d) 每 8s 追加 1 行 / 每 5s 轮询 60s（12 次轮询）→ 重算 ≤6 次",
          polls == 12 and sb.calls["n"] <= 6,
          (polls, sb.calls["n"]))
    check("d) 每 8s 追加场景重算次数 = %d（与 10s TTL 上限一致）" % sb.calls["n"],
          sb.calls["n"] == 6, sb.calls["n"])

# ---------------------------------------------------------------- e) key 互不串扰
with _Sandbox() as sb:
    _write_log(sb.log, [
        _row(100, model="M1", realm="cn"),
        _row(200, model="M2", realm="intl"),
        _row(300, model="M3", realm="cn"),
    ])
    with sb.spy():
        sb.clock[0] = 10000.0
        a1 = sb.call(sample=5000, realm="cn")
        a2 = sb.call(sample=5000, realm="cn")
        b1 = sb.call(sample=5000, realm="intl")
        b2 = sb.call(sample=5000, realm="intl")
        c1 = sb.call(sample=1, realm="cn")
        c2 = sb.call(sample=1, realm="cn")
        d1 = sb.call(sample=5000, realm="cn", range="custom", since=50, until=150)
        d2 = sb.call(sample=5000, realm="cn", range="custom", since=50, until=150)
    check("e) 4 组不同 key 各只重建 1 次（同参数第二次命中，共 4 次）",
          sb.calls["n"] == 4, sb.calls["n"])
    check("e) realm/sample/range 过滤互不串扰",
          a1.get("sampled") == 2 and set(a1.get("by_model") or {}) == {"M1", "M3"}
          and b1.get("sampled") == 1 and set(b1.get("by_model") or {}) == {"M2"}
          and c1.get("sampled") == 1 and set(c1.get("by_model") or {}) == {"M3"}
          and d1.get("sampled") == 1 and set(d1.get("by_model") or {}) == {"M1"},
          [(x.get("sampled"), sorted((x.get("by_model") or {}).keys()))
           for x in (a1, b1, c1, d1)])
    check("e) 相同参数返回一致值",
          a2 == a1 and b2 == b1 and c2 == c1 and d2 == d1)
    check("e) 缓存键为 (sample, realm, lo, hi)",
          set(P._perf_cache.keys()) == {
              (5000, "cn", None, None), (5000, "intl", None, None),
              (1, "cn", None, None), (5000, "cn", 50.0, 150.0)},
          list(P._perf_cache.keys()))

# ---------------------------------------------------------------- f) ttl<=0 bypass
with _Sandbox() as sb:
    _write_log(sb.log, [_row(100)])
    with sb.spy():
        sb.clock[0] = 10000.0
        r0 = sb.call()
        n0 = sb.calls["n"]
        r1 = sb.call(ttl=0)
        r2 = sb.call(ttl=0)
        n2 = sb.calls["n"]
        r3 = sb.call(ttl=-5)
        n3 = sb.calls["n"]
        r4 = sb.call(ttl=10)
        n4 = sb.calls["n"]
    check("f) ttl=0 连续两次都强制 bypass（每次重建 +1）",
          n0 == 1 and n2 == 3 and r0.get("sampled") == 1
          and r1.get("sampled") == 1 and r2.get("sampled") == 1,
          (n0, n2))
    check("f) ttl<0 同样 bypass",
          n3 == 4 and r3.get("sampled") == 1, (n3, r3.get("sampled")))
    check("f) bypass 写回后 ttl=10 正常命中（不再重建）",
          n4 == 4 and r4.get("sampled") == 1, (n4, r4.get("sampled")))

# ---------------------------------------------------------------- g) 缺失/空文件
with _Sandbox() as sb:
    with sb.spy():
        sb.clock[0] = 10000.0
        err = None
        try:
            g1 = sb.call()
        except Exception as exc:  # noqa: BLE001
            err = exc
            g1 = None
        check("g) 日志文件缺失不抛异常，返回 sampled=0 且含 inner_errors",
              err is None and g1 is not None and g1.get("sampled") == 0
              and "inner_errors" in g1 and sb.calls["n"] == 1,
              (repr(err), None if g1 is None else g1.get("sampled")))

with _Sandbox() as sb:
    _write_log(sb.log, [])
    with sb.spy():
        sb.clock[0] = 10000.0
        err = None
        try:
            g2 = sb.call()
        except Exception as exc:  # noqa: BLE001
            err = exc
            g2 = None
        check("g) 空文件不抛异常，返回 sampled=0 且含 inner_errors",
              err is None and g2 is not None and g2.get("sampled") == 0
              and "inner_errors" in g2 and sb.calls["n"] == 1,
              (repr(err), None if g2 is None else g2.get("sampled")))

finish()
