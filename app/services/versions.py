"""服务层：组织树版本暂存、原子生效与归档树恢复。

恢复（重新启用归档树）的语义：
- 沿用归档版本的**组织结构**，但**另起一个新版本号**，在新版本号下生成全套
  交易级 / 节点级底表；归档版本自身的底表一行不动，因此 `?v=<旧版号>` 仍展示
  归档时点的明细与合计。
- 新版本底表用切换时点已入仓的最新凭证（含归档后发生的全部补报 / 更正）计算。
- 切换仍在一个事务内完成：先校验归档树在当前凭证公司下是否完整，再生成底表，
  最后翻转 active 指针。失败则回滚，现行底表与指针不动，也不会留下恢复版。
"""
from __future__ import annotations

import hashlib

from .. import db
from . import recon, tree as tree_svc
from . import vouchers as voucher_svc


class TreeSwitchError(RuntimeError):
    """新树校验/生效失败；调用方必须回滚并继续使用原树。"""


def stage_tree(conn, label: str, filename: str, text: str) -> dict:
    """解析并暂存一个新树版本（不影响当前生效树）。"""
    nodes, row_errors = tree_svc.parse_tree_csv(text)
    company_ids = voucher_svc.voucher_company_ids(conn)
    errors = list(row_errors)
    warnings: list[str] = []
    if nodes:
        verrors, warnings = tree_svc.validate_tree(nodes, company_ids)
        errors.extend(verrors)

    ok = not errors
    created_at = recon.now_str()
    cur = conn.execute(
        """
        INSERT INTO tree_versions
            (label, source_filename, row_count, status, validation_ok,
             validation_message, tree_hash, created_at)
        VALUES (?, ?, ?, 'staged', ?, ?, ?, ?)
        """,
        (
            label or f"上传组织树 {created_at}",
            filename,
            len(nodes),
            1 if ok else 0,
            "\n".join(errors + [f"[提示] {w}" for w in warnings]),
            tree_svc.tree_hash(nodes) if nodes else "",
            created_at,
        ),
    )
    version_id = cur.lastrowid
    conn.executemany(
        """
        INSERT INTO org_nodes (version_id, node_id, node_name, parent_id, node_type, sort_order)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (version_id, n["node_id"], n["node_name"], n["parent_id"],
             n["node_type"], n["sort_order"])
            for n in nodes
        ],
    )
    return {
        "version_id": version_id,
        "node_count": len(nodes),
        "errors": errors,
        "warnings": warnings,
        "ok": ok,
    }


def _voucher_digest(vouchers: list[dict]) -> str:
    """凭证快照指纹：用于确认“预计算”与真正切换时点的凭证是否一致。"""
    return hashlib.sha256(recon.event_payload(vouchers).encode("utf-8")).hexdigest()


def _lock_for_switch(conn) -> None:
    """在读取最终快照前拿到写锁，保证切换时点之后不会再有凭证提交。"""
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


def _snapshot_under_lock(conn, nodes: list[dict], vouchers: list[dict],
                         txn_rows: list[dict], rollup: dict,
                         warnings: list[str]) -> tuple[list[dict], dict, list[str]]:
    """拿写锁并复核凭证快照；若锁等待期间有新凭证入库，锁内重新校验并整版重算。

    返回最终使用的 (txn_rows, rollup, warnings)。
    """
    digest = _voucher_digest(vouchers)
    _lock_for_switch(conn)
    current = recon.load_vouchers(conn)
    if _voucher_digest(current) == digest:
        return txn_rows, rollup, warnings

    errors, warnings = tree_svc.validate_tree(nodes, recon.voucher_company_ids(conn))
    if errors:
        raise TreeSwitchError("切换时点校验未通过，未生成生效版本：\n" + "\n".join(errors))
    txn_rows, rollup = recon.compute_recon(nodes, current)
    return txn_rows, rollup, warnings


def _flip_active(conn, version_id: int, txn_rows: list[dict], rollup: dict) -> None:
    recon.persist_recon(conn, version_id, txn_rows, rollup)
    conn.execute(
        "UPDATE tree_versions SET status='archived' "
        "WHERE status='active' AND version_id<>?",
        (version_id,),
    )
    conn.execute(
        "UPDATE tree_versions SET status='active', activated_at=? WHERE version_id=?",
        (recon.now_str(), version_id),
    )
    db.set_meta(conn, "active_tree_version", str(version_id))


def activate_version(conn, version_id: int) -> dict:
    """把指定版本原子切换为生效版本。

    - `staged`：就地生成该版全套底表后翻转指针（版本号不变）。
    - `archived`：委托 `restore_version`，另起新版本号，归档快照保持原样。
    任何一步失败都抛 TreeSwitchError，由调用方 rollback，原树与原底表不动。
    """
    version = recon.get_version(conn, version_id)
    if version is None:
        raise TreeSwitchError(f"组织树版本 #{version_id} 不存在")
    if version["status"] == "archived":
        return restore_version(conn, version_id)

    nodes = recon.get_nodes(conn, version_id)
    vouchers = recon.load_vouchers(conn)
    errors, warnings = tree_svc.validate_tree(
        nodes, recon.voucher_company_ids(conn)
    )
    if errors:
        raise TreeSwitchError("新树校验未通过，未切换，继续按原树出数：\n" + "\n".join(errors))

    # 锁外预计算；真正切换时会在写锁内复核凭证指纹，必要时重算。
    txn_rows, rollup = recon.compute_recon(nodes, vouchers)
    txn_rows, rollup, warnings = _snapshot_under_lock(
        conn, nodes, vouchers, txn_rows, rollup, warnings
    )
    _flip_active(conn, version_id, txn_rows, rollup)
    return {
        "version_id": version_id,
        "restored_from_version_id": None,
        "summary": recon.summarize(txn_rows),
        "warnings": warnings,
    }


def _base_label(label: str) -> str:
    """去掉历史恢复标记，避免反复恢复时标签越叠越长。"""
    marker = "（恢复生效，来源 V"
    while marker in label:
        idx = label.rfind(marker)
        if not label.endswith("）"):
            break
        label = label[:idx].rstrip()
    return label or "组织树"


def _insert_restored_version(conn, source, nodes: list[dict], message: str) -> int:
    """沿用归档树结构，另起版本号插入一条新的（即将生效的）版本记录。"""
    now = recon.now_str()
    cur = conn.execute(
        """
        INSERT INTO tree_versions
            (label, source_filename, row_count, status, validation_ok,
             validation_message, tree_hash, created_at, activated_at,
             restored_from_version_id)
        VALUES (?, ?, ?, 'staged', 1, ?, ?, ?, NULL, ?)
        """,
        (
            f"{_base_label(source['label'])}（恢复生效，来源 V{source['version_id']}）",
            source["source_filename"],
            len(nodes),
            message,
            tree_svc.tree_hash(nodes),
            now,
            source["version_id"],
        ),
    )
    new_id = cur.lastrowid
    conn.executemany(
        """
        INSERT INTO org_nodes (version_id, node_id, node_name, parent_id, node_type, sort_order)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        [
            (new_id, n["node_id"], n["node_name"], n["parent_id"],
             n["node_type"], n["sort_order"])
            for n in nodes
        ],
    )
    return new_id


def restore_version(conn, source_version_id: int) -> dict:
    """恢复一个已归档的组织树版本：新起版号、按最新凭证重建各级底表后生效。

    归档版本 (#source_version_id) 的 org_nodes / recon_txn / recon_node 全部保持
    归档时点快照，因此旧版链接仍显示归档时的明细和合计。
    """
    source = recon.get_version(conn, source_version_id)
    if source is None:
        raise TreeSwitchError(f"组织树版本 #{source_version_id} 不存在")
    if source["status"] != "archived":
        raise TreeSwitchError(
            f"V{source_version_id} 当前状态为 {source['status']}，只有已归档版本可以恢复；"
            "待生效版本请使用“生效换版”。"
        )

    nodes = recon.get_nodes(conn, source_version_id)
    if not nodes:
        raise TreeSwitchError(f"归档版本 V{source_version_id} 没有组织结构数据，无法恢复")

    # 恢复前置校验：归档旧树必须覆盖切换时点凭证里出现的所有公司。
    vouchers = recon.load_vouchers(conn)
    errors, warnings = tree_svc.validate_tree(
        nodes, recon.voucher_company_ids(conn)
    )
    if errors:
        raise TreeSwitchError(
            f"归档树 V{source_version_id} 不满足恢复条件（切换时点凭证公司必须全部在树中），"
            "未恢复，继续按现行底表出数：\n" + "\n".join(errors)
        )

    # 锁外预计算（不持有写锁，期间现行底表照常可查、报账照常可提交）。
    txn_rows, rollup = recon.compute_recon(nodes, vouchers)
    txn_rows, rollup, warnings = _snapshot_under_lock(
        conn, nodes, vouchers, txn_rows, rollup, warnings
    )

    # 写锁内插入恢复版并生成其底表，归档版本一行不动。
    message = "\n".join([f"[提示] {w}" for w in warnings]) or "恢复校验通过"
    new_id = _insert_restored_version(conn, source, nodes, message)
    _flip_active(conn, new_id, txn_rows, rollup)
    return {
        "version_id": new_id,
        "restored_from_version_id": source_version_id,
        "summary": recon.summarize(txn_rows),
        "warnings": warnings,
    }
