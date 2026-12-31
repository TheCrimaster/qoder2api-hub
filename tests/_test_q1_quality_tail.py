"""PR Q1：quality_snapshot 尾部读取改用 _tail_lines 的红线回归。

    python tests/_test_q1_quality_tail.py
"""
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *          # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, ["qoder_proxy.py"])

print("[q1] quality_snapshot 尾部读取语义")


def _reset_cache():
    P._QUALITY_CACHE.update({"at": 0.0, "data": None})


def _row(account, ttft_ms=None, completion_tokens=None, gen_ms=None, pad=0):
    item = {"account": account}
    if ttft_ms is not None:
        item["ttft_ms"] = ttft_ms
    if completion_tokens is not None:
        item["completion_tokens"] = completion_tokens
    if gen_ms is not None:
        item["gen_ms"] = gen_ms
    if pad:
        item["pad"] = "x" * pad
    return json.dumps(item, separators=(",", ":"))


_orig_cache = dict(P._QUALITY_CACHE)
try:
    with tempfile.TemporaryDirectory() as tmpdir:
        # ------------------------------------------------------------
        # 夹具 A：620 条有效行（>500 非空行）；含 BOM 首行、空行/空白行、
        # CRLF、末尾无换行、坏 JSON 行、无 account 行，且总字节跨多个 chunk。
        # 选定语义：_tail_lines(USAGE_LOG, limit) 取末尾 500 条“非空行”，
        # 空行不占名额；窗口正好是第 120..619 行（共 500 行），
        # 第 0..119 行（含 BOM 行、坏行、无账号行）被窗口截掉。
        # ------------------------------------------------------------
        path_a = os.path.join(tmpdir, "fixture_a.jsonl")
        with open(path_a, "wb") as fh:
            for i in range(620):
                line = _row("acct-%d" % i, ttft_ms=float(i),
                            completion_tokens=i, gen_ms=1000, pad=500)
                raw = line.encode("ascii")
                if i == 0:
                    fh.write(b"\xef\xbb\xbf" + raw + b"\r\n")   # BOM 行
                elif i == 619:
                    fh.write(raw)                               # 末尾无换行
                else:
                    fh.write(raw + b"\r\n")                     # CRLF
                if i == 50:
                    fh.write(b"{broken-json\r\n")
                    fh.write((_row("", ttft_ms=999999.0,
                                   completion_tokens=999,
                                   gen_ms=1000) + "\r\n").encode("ascii"))
                if i in (30, 200, 400):
                    fh.write(b"\r\n")                           # 空行
                    fh.write(b"   \r\n")                        # 空白行

        _reset_cache()
        with mock.patch.object(P, "USAGE_LOG", path_a):
            snap_a = P.quality_snapshot(limit=500, ttl=30.0)
        check("夹具A: 取末尾 500 条非空行（requests=500）",
              snap_a.get("requests") == 500, snap_a)
        check("夹具A: ttft_p50 钉死为 370.0",
              snap_a.get("ttft_p50_ms") == 370.0, snap_a)
        check("夹具A: ttft_p90 钉死为 570.0",
              snap_a.get("ttft_p90_ms") == 570.0, snap_a)
        check("夹具A: tps_p50 钉死为 370.0",
              snap_a.get("tps_p50") == 370.0, snap_a)

        # ------------------------------------------------------------
        # 夹具 B：物理行 >500（510 个空行填充）但非空行仅 6 条，整个文件
        # 进入尾部窗口。BOM 首行按字节 json.loads 可解析，空行/空白行不占
        # 名额；坏 JSON 行与无 account 行跳过；CRLF 与末尾无换行均可解析。
        # 期望：有效 4 条；ttft [111,333,222,555]；tps [50,10,30,20]。
        # ------------------------------------------------------------
        path_b = os.path.join(tmpdir, "fixture_b.jsonl")
        with open(path_b, "wb") as fh:
            fh.write(b"\xef\xbb\xbf"
                     + _row("bom", 111.0, 50, 1000).encode("ascii") + b"\r\n")
            for _ in range(510):
                fh.write(b"\r\n")
            fh.write((_row("b", 333.0, 10, 1000) + "\r\n").encode("ascii"))
            fh.write(b"   \r\n")
            fh.write(b"{broken\r\n")
            fh.write((_row("", 999.0, 99, 1000) + "\r\n").encode("ascii"))
            fh.write((_row("c", 222.0, 30, 1000) + "\r\n").encode("ascii"))
            fh.write(_row("d", 555.0, 20, 1000).encode("ascii"))  # 末尾无换行

        _reset_cache()
        with mock.patch.object(P, "USAGE_LOG", path_b):
            snap_b = P.quality_snapshot(limit=500, ttl=30.0)
        check("夹具B: BOM 行解析 + 空行不占名额 + 跳过坏行/无账号行（requests=4）",
              snap_b.get("requests") == 4, snap_b)
        check("夹具B: ttft_p50 钉死为 333.0",
              snap_b.get("ttft_p50_ms") == 333.0, snap_b)
        check("夹具B: ttft_p90 钉死为 555.0",
              snap_b.get("ttft_p90_ms") == 555.0, snap_b)
        check("夹具B: tps_p50 钉死为 30.0",
              snap_b.get("tps_p50") == 30.0, snap_b)

        # ------------------------------------------------------------
        # 文件不存在：返回全零/None 默认快照，不抛异常。
        # ------------------------------------------------------------
        missing = os.path.join(tmpdir, "missing.jsonl")
        _reset_cache()
        with mock.patch.object(P, "USAGE_LOG", missing):
            snap_missing = P.quality_snapshot(limit=500, ttl=30.0)
        check("缺失文件: requests=0",
              snap_missing.get("requests") == 0, snap_missing)
        check("缺失文件: ttft/tps/queue_rate 均为 None",
              snap_missing.get("ttft_p50_ms") is None
              and snap_missing.get("ttft_p90_ms") is None
              and snap_missing.get("tps_p50") is None
              and snap_missing.get("queue_rate") is None, snap_missing)

        # ------------------------------------------------------------
        # TTL 命中：不重读文件（_tail_lines 只被调用一次）。
        # ------------------------------------------------------------
        orig_tail = P._tail_lines
        tail_calls = []

        def counting_tail(path, max_lines, chunk=256 * 1024):
            tail_calls.append((path, max_lines))
            return orig_tail(path, max_lines, chunk)

        _reset_cache()
        with mock.patch.object(P, "USAGE_LOG", path_b), \
             mock.patch.object(P, "_tail_lines", side_effect=counting_tail):
            hit1 = P.quality_snapshot(limit=500, ttl=30.0)
            hit2 = P.quality_snapshot(limit=500, ttl=30.0)
        check("TTL 命中: 第二次不调用 _tail_lines",
              len(tail_calls) == 1 and tail_calls[0] == (path_b, 500),
              tail_calls)
        check("TTL 命中: 返回同一份缓存结果",
              hit2 == hit1 and hit2 is hit1, (hit1, hit2))

        # ------------------------------------------------------------
        # 缓存未命中：调用 _tail_lines(USAGE_LOG, limit)，且不对整文件调用
        # open(...).readlines()。
        # ------------------------------------------------------------
        tail_calls2 = []

        def spy_tail(path, max_lines, chunk=256 * 1024):
            tail_calls2.append((path, max_lines))
            return orig_tail(path, max_lines, chunk)

        real_open = open
        readlines_calls = []

        class _NoReadlinesFile(object):
            def __init__(self, fh):
                self._fh = fh

            def __enter__(self):
                self._fh.__enter__()
                return self

            def __exit__(self, *exc):
                return self._fh.__exit__(*exc)

            def readlines(self, *args, **kwargs):
                readlines_calls.append(1)
                raise AssertionError("quality_snapshot 不应整文件 readlines")

            def __getattr__(self, name):
                return getattr(self._fh, name)

        def guarded_open(file, mode="r", *args, **kwargs):
            fh = real_open(file, mode, *args, **kwargs)
            try:
                same = os.path.abspath(str(file)) == os.path.abspath(path_b)
            except Exception:
                same = False
            return _NoReadlinesFile(fh) if same else fh

        _reset_cache()
        with mock.patch.object(P, "USAGE_LOG", path_b), \
             mock.patch.object(P, "_tail_lines", side_effect=spy_tail), \
             mock.patch("builtins.open", side_effect=guarded_open):
            snap_miss = P.quality_snapshot(limit=7, ttl=30.0)
        check("缓存未命中: _tail_lines 被调用且 limit 原样传入",
              tail_calls2 == [(path_b, 7)], tail_calls2)
        check("缓存未命中: 未调用整文件 readlines",
              readlines_calls == [], readlines_calls)
        check("缓存未命中: 通过 _tail_lines 解析出正确分位",
              snap_miss.get("requests") == 4
              and snap_miss.get("ttft_p50_ms") == 333.0
              and snap_miss.get("ttft_p90_ms") == 555.0
              and snap_miss.get("tps_p50") == 30.0, snap_miss)
finally:
    P._QUALITY_CACHE.clear()
    P._QUALITY_CACHE.update(_orig_cache)

finish()
