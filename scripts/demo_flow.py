#!/usr/bin/env python3
"""调组 + 补报端到端试跑（仅用 Python 标准库）。

前置：服务已启动（本地 `python run.py` 或 `docker compose up`），且已执行
  python scripts/load_samples.py --reset
用法：
  python scripts/demo_flow.py [--base http://127.0.0.1:8000] [--samples samples]

脚本会真实走 HTTP：上传调组树/坏树 -> 调组期间网页补报 -> 坏树生效失败 ->
新树整版切换 -> 网页更正 -> CSV 补报 -> 页面冒烟 -> 按旧树版本查账。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.cookiejar import CookieJar

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

FAILURES: list[str] = []
CHECKS = 0


def check(cond: bool, msg: str) -> None:
    global CHECKS
    CHECKS += 1
    mark = "PASS" if cond else "FAIL"
    print(f"  [{mark}] {msg}")
    if not cond:
        FAILURES.append(msg)


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(CookieJar()))

    def request(self, path: str, data: bytes | None = None, headers: dict | None = None,
                method: str | None = None):
        url = self.base + path
        req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
        try:
            resp = self.opener.open(req, timeout=30)
            body = resp.read()
            return resp.status, body
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def get_json(self, path: str):
        status, body = self.request(path)
        return status, json.loads(body.decode("utf-8"))

    def post_json(self, path: str, payload: dict | None = None):
        data = json.dumps(payload or {}).encode("utf-8")
        return self.request(path, data=data, headers={"Content-Type": "application/json"}, method="POST")

    def post_form(self, path: str, fields: dict[str, str]):
        from urllib.parse import urlencode
        data = urlencode(fields).encode("utf-8")
        return self.request(path, data=data,
                            headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")

    def post_multipart(self, path: str, fields: dict[str, str], file_field: str,
                       filename: str, content: bytes, ctype: str = "text/csv"):
        boundary = "----demoboundary" + uuid.uuid4().hex
        buf = bytearray()
        for name, value in fields.items():
            buf += f"--{boundary}\r\n".encode()
            buf += f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
            buf += f"{value}\r\n".encode("utf-8")
        buf += f"--{boundary}\r\n".encode()
        buf += (f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
                f"Content-Type: {ctype}\r\n\r\n").encode()
        buf += content
        buf += b"\r\n"
        buf += f"--{boundary}--\r\n".encode()
        return self.request(path, bytes(buf),
                            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                            method="POST")

    def get_html(self, path: str) -> tuple[int, str]:
        status, body = self.request(path)
        return status, body.decode("utf-8", errors="replace")


def wait_ready(cli: Client, timeout: int = 60) -> None:
    print("== 等待服务就绪 ==")
    for i in range(timeout):
        try:
            status, _ = cli.request("/healthz")
            if status == 200:
                print(f"  服务已就绪（第 {i + 1} 次探测）\n")
                return
        except Exception:
            pass
        time.sleep(1)
    raise SystemExit("服务在限定时间内未就绪，请先启动 Flask / Docker Compose")


def read_sample(samples_dir: str, name: str) -> bytes:
    with open(os.path.join(samples_dir, name), "rb") as fh:
        return fh.read()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--samples", default=os.path.join(ROOT, "samples"))
    args = ap.parse_args()

    cli = Client(args.base)
    wait_ready(cli)

    # ---------- 0. 初始 V1 状态 ----------
    print("== 步骤1：核对初始 V1 树 + 9 笔凭证（6 可抵销 / 2 缺报 / 1 不符）==")
    st, ov = cli.get_json("/api/overview")
    check(st == 200 and ov.get("ok"), f"overview 可访问 (HTTP {st})")
    v1_id = ov["active_version"]["version_id"]
    check("V1" in ov["active_version"]["label"], f"当前生效树为 V1：{ov['active_version']['label']}")
    check(ov["total"] == 9, f"交易总数 9（实际 {ov['total']}）")
    check(ov["eligible_count"] == 6, f"初始可抵销 6 笔（实际 {ov['eligible_count']}）")
    check(ov["eligible_fen"] == 79_850_000, f"初始可抵销金额 79,850,000 分（实际 {ov['eligible_fen']}）")
    check(ov["missing_count"] == 2 and ov["mismatch_count"] == 1,
          f"缺报 2 / 不符 1（实际缺报 {ov['missing_count']}，不符 {ov['mismatch_count']}）")

    # ---------- 1. 上传调组树 V2 与两个坏树 ----------
    print("\n== 步骤2：上传调组树 V2（C1002 杭州制造划归华南制造中心）与坏树样例 ==")
    st, body = cli.post_multipart(
        "/api/tree/upload",
        {"label": "V2-调组：杭州制造 C1002 由华东制造中心划归华南制造中心"},
        "tree_file", "org_tree_v2_adjust.csv",
        read_sample(args.samples, "org_tree_v2_adjust.csv"),
    )
    up = json.loads(body.decode())
    check(st == 200 and up.get("ok"), f"调组树上传并校验通过 (HTTP {st}, {up.get('error', '')})")
    v2_id = up.get("version_id")
    check(isinstance(v2_id, int), f"调组树获得版本号 V#{v2_id}")

    st, body = cli.post_multipart(
        "/api/tree/upload", {"label": "坏树-环路"},
        "tree_file", "org_tree_bad_cycle.csv",
        read_sample(args.samples, "org_tree_bad_cycle.csv"),
    )
    bad_cycle = json.loads(body.decode())
    check(st == 422 and not bad_cycle.get("ok") and "环路" in bad_cycle.get("error", ""),
          f"环路坏树校验被拒 (HTTP {st})：{bad_cycle.get('error', '').splitlines()[0] if bad_cycle.get('error') else ''}")
    bad_cycle_id = bad_cycle.get("version_id")

    st, body = cli.post_multipart(
        "/api/tree/upload", {"label": "坏树-丢失记账公司C2003"},
        "tree_file", "org_tree_bad_missing_company.csv",
        read_sample(args.samples, "org_tree_bad_missing_company.csv"),
    )
    bad_missing = json.loads(body.decode())
    check(st == 422 and "C2003" in bad_missing.get("error", "") and "保留记账公司" in bad_missing.get("error", ""),
          "缺记账公司的新树被“保留记账公司”规则拒绝")
    bad_missing_id = bad_missing.get("version_id")

    # ---------- 2. 调组期间补报 T6（网页表单，元 -> 分） ----------
    print("\n== 步骤3：调组暂存期间，用网页表单对 TX20261106 补报买方金额 88000.00 元 ==")
    st, _ = cli.post_form("/vouchers/save", {
        "txn_no": "TX20261106", "txn_date": "2026-11-15",
        "seller_id": "C2002", "buyer_id": "C2003",
        "seller_name": "深圳电子有限公司", "buyer_name": "东莞制造有限公司",
        "seller_amount_yuan": "88000.00", "buyer_amount_yuan": "88000.00",
        "memo": "调组期间买方补报",
    })
    check(st == 200, f"补报表单提交成功并跟随重定向 (HTTP {st})")

    st, ov = cli.get_json("/api/overview")
    check(ov["active_version"]["version_id"] == v1_id,
          f"调组未生效，正式出数仍用原树 V#{v1_id}（实际 V#{ov['active_version']['version_id']}）")
    check(ov["eligible_count"] == 7 and ov["eligible_fen"] == 88_650_000,
          f"补报即时计入原树：可抵销 7 笔 / 88,650,000 分（实际 {ov['eligible_count']} 笔 / {ov['eligible_fen']}）")
    check(ov["missing_count"] == 1 and ov["mismatch_count"] == 1,
          f"剩余待核：缺报 1(TX20261108) / 不符 1(TX20261107)（实际 {ov['missing_count']}/{ov['mismatch_count']}）")

    st, org = cli.get_json("/api/org/GHN-M")
    check(st == 200 and org["stats"]["own_eligible_count"] == 1
          and org["stats"]["own_eligible_fen"] == 8_800_000,
          f"原树 V1 下 GHN-M 本级新增 T6 抵销 1 笔 / 8,800,000 分（实际 "
          f"{org['stats']['own_eligible_count']} 笔 / {org['stats']['own_eligible_fen']}）")
    st, org_gd = cli.get_json("/api/org/GHD")
    check(org_gd["stats"]["own_eligible_count"] == 1
          and org_gd["stats"]["own_eligible_fen"] == 12_500_000,
          f"调组期间 T1 仍按原树归 GHD 本级（1 笔 / 12,500,000 分；实际 "
          f"{org_gd['stats']['own_eligible_count']} / {org_gd['stats']['own_eligible_fen']}）")

    # ---------- 3. 换树失败 -> 继续原树 ----------
    print("\n== 步骤4：尝试生效两个坏树，验证失败回滚、继续按原树出数 ==")
    st, body = cli.post_json(f"/api/tree/activate/{bad_cycle_id}")
    res = json.loads(body.decode())
    check(st == 422 and not res.get("ok") and "环路" in res.get("error", ""),
          f"环路树生效被拒 (HTTP {st})")
    st, ov = cli.get_json("/api/overview")
    check(ov["active_version"]["version_id"] == v1_id and ov["eligible_fen"] == 88_650_000,
          "换树失败后生效指针仍是 V1，数字不变")

    st, body = cli.post_json(f"/api/tree/activate/{bad_missing_id}")
    res = json.loads(body.decode())
    check(st == 422 and "C2003" in res.get("error", ""), "丢失记账公司的树生效被拒")
    st, ov = cli.get_json("/api/overview")
    check(ov["active_version"]["version_id"] == v1_id, "第二次失败后仍按原树 V1 出数")

    # ---------- 4. 生效 V2：各级底表整版换版，含最新凭证 ----------
    print("\n== 步骤5：生效调组树 V2，各级底表整版切换（含刚补报的 T6）==")
    st, body = cli.post_json(f"/api/tree/activate/{v2_id}")
    res = json.loads(body.decode())
    check(st == 200 and res.get("ok"), f"V2 生效成功 (HTTP {st})：{res.get('error', '')}")
    st, ov = cli.get_json("/api/overview")
    check(ov["active_version"]["version_id"] == v2_id, f"生效指针已切到 V#{v2_id}")
    check(ov["eligible_count"] == 7 and ov["eligible_fen"] == 88_650_000,
          f"换版计入最新凭证，集团可抵销总额不变 7 笔 / 88,650,000 分（实际 {ov['eligible_count']}/{ov['eligible_fen']}）")

    st, g00 = cli.get_json("/api/org/G00")
    check(g00["stats"]["own_eligible_count"] == 2 and g00["stats"]["own_eligible_fen"] == 44_500_000,
          f"V2 下集团总部本级承接 T1+T3：2 笔 / 44,500,000 分（实际 "
          f"{g00['stats']['own_eligible_count']}/{g00['stats']['own_eligible_fen']}）")
    check(g00["stats"]["own_pending_count"] == 1, "G00 本级仍有 T7 金额不符待核 1 笔")

    st, ghd = cli.get_json("/api/org/GHD")
    check(ghd["stats"]["own_eligible_count"] == 0, "T1 迁出后华东大区本级可抵销为 0")
    check(ghd["stats"]["subtree_eligible_count"] == 1
          and ghd["stats"]["subtree_eligible_fen"] == 4_200_000,
          f"华东含下级仅剩 GHD-S 的 T5：1 笔 / 4,200,000 分（实际 "
          f"{ghd['stats']['subtree_eligible_count']}/{ghd['stats']['subtree_eligible_fen']}）")
    check(ghd["stats"]["subtree_pending_count"] == 1, "华东子树仍有 T8 卖方缺报 1 笔")

    st, gnm = cli.get_json("/api/org/GHN-M")
    check(gnm["stats"]["own_eligible_count"] == 2
          and gnm["stats"]["own_eligible_fen"] == 24_600_000,
          f"华南制造中心本级承接 T4(迁入) + T6(补报)：2 笔 / 24,600,000 分（实际 "
          f"{gnm['stats']['own_eligible_count']}/{gnm['stats']['own_eligible_fen']}）")
    st, ghn = cli.get_json("/api/org/GHN")
    check(ghn["stats"]["subtree_eligible_count"] == 4
          and ghn["stats"]["subtree_eligible_fen"] == 39_950_000,
          f"华南大区含下级合计 4 笔 / 39,950,000 分（实际 "
          f"{ghn['stats']['subtree_eligible_count']}/{ghn['stats']['subtree_eligible_fen']}）")

    st, vl = cli.get_json("/api/vouchers?status=eligible")
    by_no = {v["txn_no"]: v for v in vl["vouchers"]}
    check(by_no["TX20261101"]["lca_id"] == "G00",
          f"T1 调组后抵销层级由 GHD 上移到 G00（实际 {by_no['TX20261101']['lca_id']}）")
    check(by_no["TX20261104"]["lca_id"] == "GHN-M",
          f"T4 随 C1002 调入后归属 GHN-M（实际 {by_no['TX20261104']['lca_id']}）")

    # ---------- 5. 换版后网页更正 T7 ----------
    print("\n== 步骤6：换版后网页更正 TX20261107 买方金额 4990.00 -> 5000.00 元 ==")
    st, _ = cli.post_form("/vouchers/save", {
        "txn_no": "TX20261107", "txn_date": "2026-11-18",
        "seller_id": "C9001", "buyer_id": "C1001",
        "seller_name": "集团共享服务有限公司", "buyer_name": "上海销售有限公司",
        "seller_amount_yuan": "5000.00", "buyer_amount_yuan": "5000.00",
        "memo": "更正买方入账金额",
    })
    check(st == 200, f"更正表单提交成功 (HTTP {st})")
    st, ov = cli.get_json("/api/overview")
    check(ov["eligible_count"] == 8 and ov["eligible_fen"] == 89_150_000
          and ov["mismatch_count"] == 0,
          f"T7 更正后可抵销 8 笔 / 89,150,000 分，不符清零（实际 {ov['eligible_count']}/{ov['eligible_fen']}）")
    st, g00 = cli.get_json("/api/org/G00")
    check(g00["stats"]["own_eligible_count"] == 3 and g00["stats"]["own_eligible_fen"] == 45_000_000,
          f"G00 本级可抵销增至 3 笔 / 45,000,000 分（含 T7；实际 "
          f"{g00['stats']['own_eligible_count']}/{g00['stats']['own_eligible_fen']}）")

    # ---------- 6. CSV 补报 T8（样例文件同时含 T6/T7 重复提交，应合并无变化） ----------
    print("\n== 步骤7：上传 samples/vouchers_supplement.csv（T8 补报；T6/T7 重复行合并） ==")
    st, body = cli.post_multipart(
        "/api/vouchers/upload", {}, "voucher_file",
        "vouchers_supplement.csv", read_sample(args.samples, "vouchers_supplement.csv"),
    )
    up = json.loads(body.decode())
    r = up.get("result", {})
    check(st == 200 and up.get("ok"), f"补报 CSV 上传成功 (HTTP {st})，行错误 {len(up.get('row_errors', []))}")
    # 脚本前面已用网页表单补过 T6、更正过 T7；CSV 再带这三行时，金额合并不重复造交易，
    # 备注等非空字段以本次提交为准，因此 updated 可能为 1~3，关键是 created=0 且全部就绪。
    check(r.get("created") == 0 and r.get("updated", 0) >= 1,
          f"按交易号合并、不新增重复交易：新增 {r.get('created')} / 更新 {r.get('updated')} / 无变化 {r.get('unchanged')}")
    st, ov = cli.get_json("/api/overview")
    check(ov["total"] == 9 and ov["eligible_count"] == 9
          and ov["eligible_fen"] == 91_450_000 and ov["pending_count"] == 0,
          f"9 笔全部金额一致可抵销，合计 91,450,000 分 = 914,500.00 元（实际 "
          f"{ov['eligible_count']} 笔 / {ov['eligible_fen']} 分 / 待核 {ov['pending_count']}）")

    # 同一补报 CSV 再传一次：所有非空字段与库内一致，应全部“无变化”（幂等）
    st, body = cli.post_multipart(
        "/api/vouchers/upload", {}, "voucher_file",
        "vouchers_supplement.csv", read_sample(args.samples, "vouchers_supplement.csv"),
    )
    r2 = json.loads(body.decode()).get("result", {})
    check(r2.get("created") == 0 and r2.get("updated") == 0 and r2.get("unchanged") == 3,
          f"重复上传同一补报文件幂等：新增 {r2.get('created')} / 更新 {r2.get('updated')} / 无变化 {r2.get('unchanged')}")
    st, ghd_s = cli.get_json("/api/org/GHD-S")
    check(ghd_s["stats"]["own_eligible_count"] == 2
          and ghd_s["stats"]["own_eligible_fen"] == 6_500_000,
          f"华东销售中心本级 T5+T8 共 2 笔 / 6,500,000 分（实际 "
          f"{ghd_s['stats']['own_eligible_count']}/{ghd_s['stats']['own_eligible_fen']}）")
    st, g00 = cli.get_json("/api/org/G00")
    check(g00["stats"]["subtree_eligible_count"] == 9
          and g00["stats"]["subtree_eligible_fen"] == 91_450_000,
          "集团总部含下级抵销合计 9 笔 / 91,450,000 分，与全量一致")

    # ---------- 7. 恢复归档树 V1：另起版号、旧快照不变 ----------
    print("\n== 步骤8：恢复归档树 V1（另起版号重建各级底表，旧版链接保持归档快照） ==")
    # V1 在切换到 V2 时归档，快照包含切换前已补报的 T6，但不含切换后的 T7 更正 / T8 补报：
    # GHD-S 本级仍只有 T5（4.2M），T7 在 G00 本级仍为待核——这正是旧版链接应保持的归档时点。
    st, v1_before = cli.get_json(f"/api/org/GHD-S?v={v1_id}")
    check(st == 200 and v1_before["stats"]["own_eligible_fen"] == 4_200_000
          and v1_before["stats"]["own_pending_count"] == 1,
          f"恢复前 V1 归档快照 GHD-S 本级仅 T5 4,200,000 分、T8 仍待核（实际 "
          f"{v1_before['stats']['own_eligible_fen']} 分 / 待核 {v1_before['stats']['own_pending_count']}）")
    st, v1_g00_before = cli.get_json(f"/api/org/G00?v={v1_id}")
    check(v1_g00_before["stats"]["own_eligible_fen"] == 47_800_000
          and v1_g00_before["stats"]["own_pending_count"] == 1,
          "恢复前 V1 归档快照 G00 本级 47,800,000 分且 T7 仍待核")

    # 恢复期间照常查现行底表：并发读取应保持成功
    read_errors = []

    def _reader():
        for _ in range(15):
            s, o = cli.get_json("/api/overview")
            if s != 200 or not o.get("ok"):
                read_errors.append(s)

    th = threading.Thread(target=_reader)
    th.start()
    st, body = cli.post_json(f"/api/tree/activate/{v1_id}")
    res = json.loads(body.decode())
    th.join()
    check(st == 200 and res.get("ok"), f"恢复归档树 V1 成功 (HTTP {st})：{res.get('error', '')}")
    check(not read_errors, f"恢复期间并发查询现行底表/看板共 15 次全部成功（失败 {len(read_errors)} 次）")
    new_id = res.get("active_version_id")
    check(res.get("restore") is True and isinstance(new_id, int) and new_id != v1_id,
          f"恢复操作另起新版本号 V#{new_id}（来源 V#{v1_id}，旧版号不变）")
    check(res.get("restored_from_version_id") == v1_id,
          f"版本记录标记来源归档版 V#{res.get('restored_from_version_id')}")

    st, ov = cli.get_json("/api/overview")
    check(ov["active_version"]["version_id"] == new_id,
          f"生效指针切到恢复版 V#{new_id}（实际 V#{ov['active_version']['version_id']}）")
    check(ov["eligible_count"] == 9 and ov["eligible_fen"] == 91_450_000,
          f"恢复版计入切换前全部补报/更正：9 笔 / 91,450,000 分（实际 {ov['eligible_count']} / {ov['eligible_fen']}）")

    # 恢复版沿用 V1 组织结构：T1 回 GHD 本级、T4 回 G00 本级
    st, ghd_new = cli.get_json(f"/api/org/GHD?v={new_id}")
    check(ghd_new["stats"]["own_eligible_count"] == 1
          and ghd_new["stats"]["own_eligible_fen"] == 12_500_000,
          "恢复版沿用 V1 结构：T1 回到 GHD 本级 1 笔 / 12,500,000 分")
    st, g00_new = cli.get_json(f"/api/org/G00?v={new_id}")
    check(g00_new["stats"]["own_eligible_fen"] == 48_300_000,
          f"恢复版 G00 本级含 T3+T4+T7 更正后 48,300,000 分（实际 {g00_new['stats']['own_eligible_fen']}）")
    check(g00_new["stats"]["subtree_eligible_fen"] == 91_450_000,
          "恢复版集团含下级合计 9 笔 / 91,450,000 分，各级底表一起生效")

    # 旧版链接仍显示归档时点明细与合计
    st, v1_after = cli.get_json(f"/api/org/GHD-S?v={v1_id}")
    check(st == 200 and v1_after["stats"]["own_eligible_fen"] == 4_200_000
          and v1_after["stats"]["own_pending_count"] == 1,
          f"旧版链接 ?v={v1_id} 仍显示归档时点：GHD-S 本级仅 T5 4,200,000 分、T8 待核"
          f"（未被恢复版回写；实际 {v1_after['stats']['own_eligible_fen']}）")
    st, v1_g00_after = cli.get_json(f"/api/org/G00?v={v1_id}")
    check(v1_g00_after["stats"]["own_eligible_fen"] == 47_800_000
          and v1_g00_after["stats"]["own_pending_count"] == 1,
          "旧版 G00 仍为归档快照 47,800,000 分且 T7 待核，明细未被归档后补报污染")
    st, vl_active = cli.get_json("/api/vouchers")
    by_no_active = {v["txn_no"]: v for v in vl_active["vouchers"]}
    check(by_no_active["TX20261106"]["classify"] == "eligible",
          f"现行凭证查询按恢复版出数：T6 已可抵销（实际 {by_no_active['TX20261106']['classify']}）")
    st, page_v1 = cli.get_html(f"/org/G00?v={v1_id}")
    check(st == 200 and "非生效版本" in page_v1, "旧版页面明确标注为非生效版本")

    # ---------- 8. 恢复失败：归档旧树缺少凭证公司 -> 拒绝，继续现行底表 ----------
    print("\n== 步骤9：恢复失败样例——归档后入库了旧树没有的公司，恢复被拒 ==")
    st, body = cli.post_multipart(
        "/api/vouchers/upload", {}, "voucher_file",
        "vouchers_restore_bad_company.csv",
        read_sample(args.samples, "vouchers_restore_bad_company.csv"),
    )
    bad_up = json.loads(body.decode())
    check(st == 200 and bad_up.get("ok"), f"录入旧树缺失公司 C3001 的新凭证 (HTTP {st})")
    st, ov = cli.get_json("/api/overview")
    before_count, before_fen = ov["eligible_count"], ov["eligible_fen"]
    st, versions_before = cli.get_json("/api/versions")
    vcount_before = len(versions_before["versions"])
    st, body = cli.post_json(f"/api/tree/activate/{v1_id}")
    res = json.loads(body.decode())
    err_last = (res.get("error") or "").splitlines()[0] if res.get("error") else ""
    check(st == 422 and not res.get("ok") and "C3001" in res.get("error", "")
          and "恢复" in err_last and "未恢复" in err_last,
          f"归档树缺少凭证公司 C3001，恢复被拒 (HTTP {st})：{err_last}")
    st, ov = cli.get_json("/api/overview")
    check(ov["active_version"]["version_id"] == new_id,
          f"恢复失败后继续使用现行底表 V#{new_id}（实际 V#{ov['active_version']['version_id']}）")
    check(ov["eligible_count"] == before_count and ov["eligible_fen"] == before_fen,
          f"恢复失败不改动现行底表数字（{before_count} 笔 / {before_fen} 分保持不变）")
    st, v1_fail_link = cli.get_json(f"/api/org/G00?v={v1_id}")
    check(v1_fail_link["stats"]["own_eligible_fen"] == 47_800_000,
          "恢复失败后旧版链接仍显示归档时点快照 47,800,000 分")
    st, versions_after = cli.get_json("/api/versions")
    vids = {v["version_id"]: v for v in versions_after["versions"]}
    check(len(versions_after["versions"]) == vcount_before and vids[v1_id]["status"] == "archived",
          f"恢复失败不产生新版本记录（仍 {len(versions_after['versions'])} 个版本，V#{v1_id} 仍 archived）")
    check(vids[new_id]["status"] == "active", f"恢复失败后现行底表 V#{new_id} 仍为生效中")

    # ---------- 9. HTML 页面冒烟 ----------
    print("\n== 步骤10：主要 HTML 页面冒烟与关键文案/金额 ==")
    page_checks = [
        ("/", ["核对看板", "914,500.00"]),
        ("/tree", ["各级底表", "914,500.00", "杭州制造"]),
        ("/tree/versions", ["版本列表", "校验未通过", "恢复版", "恢复生效", "已归档"]),
        ("/org/G00", ["含下级抵销合计", "483,000.00", "本级明细"]),
        ("/org/GHN-M", ["88,000.00", "东莞制造"]),
        ("/vouchers", ["TX20261108", "往来凭证"]),
        ("/vouchers/TX20261106/edit", ["补报", "88000.00"]),
        (f"/org/G00?v={v1_id}", ["非生效版本", "478,000.00"]),
        (f"/org/G00?v={new_id}", ["恢复", "483,000.00"]),
    ]
    for path, needles in page_checks:
        status, html = cli.get_html(path)
        ok = status == 200 and all(n in html for n in needles)
        check(ok, f"GET {path} -> {status}，包含 {needles}")
        if not ok and status == 200:
            missing = [n for n in needles if n not in html]
            print(f"      缺少文案：{missing}")

    print("\n" + "=" * 64)
    if FAILURES:
        print(f"试跑完成：{CHECKS - len(FAILURES)}/{CHECKS} 项断言通过，{len(FAILURES)} 项失败：")
        for m in FAILURES:
            print("  -", m)
        return 1
    print(f"试跑全部通过：{CHECKS} 项断言 ✅（调组中补报 → 坏树失败 → 整版换版 → 更正/补报 → 旧树查账）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
