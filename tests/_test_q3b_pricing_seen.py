# -*- coding: utf-8 -*-
"""PR #Q3b: /pricing seen 模型集合按 30s 时间桶 + 文件身份缓存。

    python tests/_test_q3b_pricing_seen.py

钉住判据：
  ① 同桶内复用扫描结果：同桶追加新行不再全扫，返回独立 set（改返回值不污染缓存）；
  ② 跨桶（桶号变化）自动重建：新追加模型可见；
  ③ 文件替换（ino 变化 / USAGE_LOG 路径变化）同桶内立即重建；
  ④ 同路径同 inode 截断重写（缓存记录 size > 当前大小）同桶内立即重建，
     且截断重建结果本身也进缓存：紧接着再调不重复全扫；
  ⑤ /pricing 响应字段不变：table 与 qoder_pricing.table(USAGE_DIR) 一致，
     unpriced 随 seen 集合在同桶/跨桶下的行为正确。
"""
import json
import os
import shutil
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from _suite_head import *        # noqa: F401,F403

P, A = bootstrap()
declare_suite(__file__, ["qoder_proxy.py"])
import qoder_cache as QC         # noqa: E402
import qoder_pricing as PR       # noqa: E402

tmp = tempfile.mkdtemp(prefix="qd-pricing-seen-")
orig_log = P.USAGE_LOG
orig_cache = P._PRICING_SEEN_CACHE
orig_bucket = P._pricing_seen_bucket
orig_scan = P._scan_pricing_seen_models


class _ScanSpy(object):
    def __init__(self):
        self.n = 0

    def __call__(self):
        self.n += 1
        return orig_scan()


def usage_line(model):
    return json.dumps({"at": 1700000000.0, "model": model,
                       "prompt_tokens": 10, "completion_tokens": 1},
                      ensure_ascii=False) + "\n"


def write_file(name, models):
    path = os.path.join(tmp, name)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for m in models:
            fh.write(usage_line(m))
    P.USAGE_LOG = path
    return path


def append_model(path, model):
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(usage_line(model))


def invoke_pricing():
    captured = {}

    def _json(code, obj, extra_headers=None):
        captured["code"] = code
        captured["body"] = obj
        return obj

    h = object.__new__(P.Handler)
    h.path = "/pricing"
    h.client_address = ("127.0.0.1", 0)
    h._panel_ok = lambda: True
    h._authorized = lambda: True
    h._json = _json
    P.Handler.do_GET(h)
    return captured


try:
    # ① 同桶追加 + 跨桶重建
    P._PRICING_SEEN_CACHE = QC.JsonResultCache()
    bucket = {"n": 100}
    P._pricing_seen_bucket = lambda: bucket["n"]
    spy = _ScanSpy()
    P._scan_pricing_seen_models = spy

    p1 = write_file("t1.jsonl", ["known-a", "known-b"])
    s1 = P._pricing_seen_models()
    check("同桶首次调用返回原集合且全扫 1 次",
          s1 == {"known-a", "known-b"} and spy.n == 1, (s1, spy.n))

    append_model(p1, "appended-c")
    s2 = P._pricing_seen_models()
    check("同桶内追加新行后仍返回旧集合且不再全扫",
          s2 == {"known-a", "known-b"} and spy.n == 1, (s2, spy.n))
    check("返回的是新 set 对象（非缓存共享引用）",
          isinstance(s2, set) and s2 is not s1, (type(s2), s2 is s1))
    s2.add("mutated-x")
    s3 = P._pricing_seen_models()
    check("修改返回值不污染缓存",
          "mutated-x" not in s3 and spy.n == 1, (s3, spy.n))

    bucket["n"] += 1
    s4 = P._pricing_seen_models()
    check("跨桶后重建扫描 2 次且新追加模型出现",
          spy.n == 2 and s4 == {"known-a", "known-b", "appended-c"},
          (spy.n, s4))

    # ② 文件替换（ino 变化）与路径变化
    P._PRICING_SEEN_CACHE = QC.JsonResultCache()
    bucket = {"n": 200}
    P._pricing_seen_bucket = lambda: bucket["n"]
    spy = _ScanSpy()
    P._scan_pricing_seen_models = spy

    p2 = write_file("t2.jsonl", ["old-only"])
    r1 = P._pricing_seen_models()
    check("替换前首次扫描 1 次", r1 == {"old-only"} and spy.n == 1,
          (r1, spy.n))
    replacement = os.path.join(tmp, "t2-new.tmp")
    with open(replacement, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(usage_line("new-only"))
    os.replace(replacement, p2)
    r2 = P._pricing_seen_models()
    check("同桶内 ino 变化（os.replace）立即重建，不返回旧集合",
          r2 == {"new-only"} and spy.n == 2, (r2, spy.n))

    write_file("t2b.jsonl", ["path-two"])
    r3 = P._pricing_seen_models()
    check("同桶内 USAGE_LOG 路径变化立即重建",
          r3 == {"path-two"} and spy.n == 3, (r3, spy.n))

    # ③ 同路径同 ino 截断重写
    P._PRICING_SEEN_CACHE = QC.JsonResultCache()
    bucket = {"n": 300}
    P._pricing_seen_bucket = lambda: bucket["n"]
    spy = _ScanSpy()
    P._scan_pricing_seen_models = spy

    p3 = write_file("t3.jsonl", ["long-a", "long-b", "long-c", "long-d"])
    size_before = os.path.getsize(p3)
    ino1 = os.stat(p3).st_ino
    r1 = P._pricing_seen_models()
    check("截断前首次扫描返回长集合",
          r1 == {"long-a", "long-b", "long-c", "long-d"} and spy.n == 1,
          (r1, spy.n))

    with open(p3, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(usage_line("short-a"))
    ino2 = os.stat(p3).st_ino
    size_after = os.path.getsize(p3)
    check("夹具：同 ino 且文件变短",
          ino1 == ino2 and size_after < size_before,
          (ino1, ino2, size_before, size_after))

    r2 = P._pricing_seen_models()
    check("同桶内文件截断立即重建，返回短文件模型集合",
          r2 == {"short-a"} and spy.n == 2, (r2, spy.n))
    r3 = P._pricing_seen_models()
    check("截断重建结果已缓存：紧接着再调不重复全扫",
          r3 == {"short-a"} and spy.n == 2, (r3, spy.n))

    # 日志不存在：空集合不抛异常
    P._PRICING_SEEN_CACHE = QC.JsonResultCache()
    bucket = {"n": 350}
    P._pricing_seen_bucket = lambda: bucket["n"]
    spy = _ScanSpy()
    P._scan_pricing_seen_models = spy
    P.USAGE_LOG = os.path.join(tmp, "missing-q3b.jsonl")
    r_missing = P._pricing_seen_models()
    check("USAGE_LOG 不存在返回空 set 且不抛异常",
          r_missing == set() and spy.n == 1, (r_missing, spy.n))

    # ④ /pricing 响应字段与缓存行为
    P._PRICING_SEEN_CACHE = QC.JsonResultCache()
    bucket = {"n": 400}
    P._pricing_seen_bucket = lambda: bucket["n"]
    spy = _ScanSpy()
    P._scan_pricing_seen_models = spy

    p4 = write_file("t4.jsonl", ["deepseek-v4-flash", "totally-unknown-model"])
    r = invoke_pricing()
    body = r["body"]
    check("/pricing 返回 200/ok",
          r["code"] == 200 and body.get("ok") is True,
          (r["code"], body.get("ok")))
    check("unpriced 只含未定价模型并排序",
          body.get("unpriced") == ["totally-unknown-model"],
          body.get("unpriced"))
    check("table 与 qoder_pricing.table(USAGE_DIR) 当前返回值一致",
          body.get("table") == PR.table(P.USAGE_DIR),
          (body.get("table"), PR.table(P.USAGE_DIR)))
    check("note 字段保持原样",
          body.get("note") == "参考 OpenRouter 公布价折算，仅用于估算，不能用于结算；"
                              "可在 usage/pricing-overrides.json 覆盖单价",
          body.get("note"))
    check("/pricing 路径下也触发缓存（首次扫描 1 次）",
          spy.n == 1, spy.n)

    append_model(p4, "another-unknown-model")
    r_same = invoke_pricing()
    check("同桶内 /pricing 命中缓存且 unpriced 暂未含新模型",
          spy.n == 1
          and r_same["body"].get("unpriced") == ["totally-unknown-model"],
          (spy.n, r_same["body"].get("unpriced")))
    bucket["n"] += 1
    r_next = invoke_pricing()
    check("跨桶后 /pricing unpriced 含新追加未知模型",
          spy.n == 2
          and r_next["body"].get("unpriced")
          == ["another-unknown-model", "totally-unknown-model"],
          (spy.n, r_next["body"].get("unpriced")))
finally:
    P.USAGE_LOG = orig_log
    P._PRICING_SEEN_CACHE = orig_cache
    P._pricing_seen_bucket = orig_bucket
    P._scan_pricing_seen_models = orig_scan
    shutil.rmtree(tmp, ignore_errors=True)

finish()
