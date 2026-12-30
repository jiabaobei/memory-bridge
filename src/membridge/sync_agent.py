"""自动同步引擎：按记忆重要程度自动上云 + 自动取回（v0.5.0，用户零点击）。

重要程度规则（在项目里规定死，见 RFC-001）：
- 重要记忆 = confidence ≥ 0.8，或被访问 ≥ 2 次，或带 important/重要 标签
  → **立即上云**
- 普通记忆 → 攒够 5 条，或距上次发布 ≥ 24 小时，才批量上云
- migration=local 的记忆 **永不上云**（PAMS L1，优先级高于一切）

入口：membridge autosync（由 init 注册的 Windows 计划任务每 15 分钟调用；
也可手动运行）。v0.31 起加密口令由**源码种子确定性派生**（channel.derive_key），
各端零输入；本机历史口令（保险库 / MEMBRIDGE_PASSPHRASE 环境变量）一律让位
于它，且不一致时会明确告警——它们跨机互不可见，盖住派生值只会让同一通道发出
两种钥匙的包，他端时好时坏。
"""

from __future__ import annotations

import json
import os
import time
from typing import Dict, List, Optional, Tuple

from . import capabilities, dss, session_ingest
from . import channel as _channel
from .dss import Delta
from .embeddings import embedder_identity
from .node import MemoryNode
from .privacy import classify_scene, default_migration
from .san import build_edges, build_entity_edges
from .store import MemoryStore, default_db_path
from .transport import FolderTransport
from .vault import load_passphrase

IMPORTANT_CONFIDENCE = 0.8
IMPORTANT_ACCESS = 2
IMPORTANT_TAGS = ("important", "重要")
ROUTINE_BATCH = 5
ROUTINE_MAX_DELAY_HOURS = 24.0
LAST_PUBLISH_KEY = "last_publish_at"


def is_important(node) -> bool:
    if node.migration == "local":
        return False
    if node.confidence >= IMPORTANT_CONFIDENCE:
        return True
    if node.access_count >= IMPORTANT_ACCESS:
        return True
    return any(t.lower() in IMPORTANT_TAGS for t in node.tags)


def _split_by_importance(delta: Delta) -> Tuple[List[Dict], List[Dict]]:
    important, routine = [], []
    for n in delta.nodes:
        node = MemoryNode.from_dict(n) if isinstance(n, dict) else n
        (important if is_important(node) else routine).append(n)
    return important, routine


def _filter_edges(delta: Delta, node_ids: set) -> List:
    return [e for e in delta.edges if e[0] in node_ids and e[1] in node_ids]


def _filter_edges_v2(delta: Delta, node_ids: set) -> List:
    return [e for e in delta.edges_v2 if e[0] in node_ids and e[1] in node_ids]


def _subset_delta(delta: Delta, nodes: List[Dict]) -> Delta:
    """v0.34.1：按子集节点构造差分包，并完整保留 seq/schema/schema_fp/edges_v2。"""
    ids = {n["node_id"] for n in nodes}
    return Delta(
        from_device=delta.from_device, to_device=delta.to_device,
        nodes=nodes, edges=_filter_edges(delta, ids),
        edges_v2=_filter_edges_v2(delta, ids), embedder=delta.embedder,
        seq=delta.seq, schema=delta.schema, schema_fp=delta.schema_fp,
    )


def _hours_since_last_publish(store: MemoryStore) -> float:
    raw = store._get_meta(LAST_PUBLISH_KEY)
    if not raw:
        return float("inf")
    return (time.time() - float(raw)) / 3600.0


def _folder_round(netdisk: str, out, db_path: Optional[str] = None) -> None:
    """v0.24：文件夹级双向并入自动循环。

    rclone 接线的机器先对齐文件夹再跑包级；本机有云盘客户端的机器没有
    授权段（has_remote 为假）静默跳过——客户端自己维持文件夹同步。
    v0.27：接线状态改由 netdisk_sync 统一读写（本机文件，不再放通道目录）。
    """
    from . import netdisk_sync

    state = netdisk_sync.load_state(db_path, netdisk)
    for provider in sorted(
            state,
            key=lambda k: 0 if (state[k] or {}).get("role") == "primary" else 1):
        conf = state[provider] or {}
        if not netdisk_sync.has_remote(provider):
            continue
        _ok, detail = netdisk_sync.bisync(
            netdisk, conf.get("remote_path", "membridge"), provider=provider)
        out(f"网盘双向：{detail}")


def ingest_new_sessions(store, out=print) -> int:
    """v0.33.2：autosync 前先把新会话采进库（补 Ingest 闭环）。

    真机事故（2026-11-24）：计划任务每 15 分钟准时跑、结果码 0，但用户
    「从没实现自动同步」——根因是 autosync 只搬运已在库里的记忆，会话与
    日志从不进库，于是每 15 分钟空跑、输出「没有需要发布的新记忆」。
    session-ingest 已能采集，但要人手执行；把它并进 autosync 才真正零点击。

    与 cmd_session_ingest 同一套写库约定：逐条按内容精确判重、隐私词照走
    PAMS、只新增节点并重建边，不改写任何既有记忆。任何异常都不阻断同步。
    """
    try:
        root = session_ingest.default_projects_dir()
        if not root.exists():
            out(f"会话采集：归档目录不存在，跳过（{root}）")
            return 0
        entries = session_ingest.scan(root)
        if not entries:
            out("会话采集：没有可索引的会话")
            return 0
        embedder = capabilities.best_embedder()
        if not store._get_meta("embedder_id"):
            store._set_meta("embedder_id",
                            json.dumps(embedder_identity(embedder), ensure_ascii=False))
        added = dup = 0
        for entry in entries:
            if session_ingest.has_session_index(store, entry):
                dup += 1
                continue
            content = session_ingest.index_line(entry)
            node = MemoryNode(
                content=content,
                embedding=embedder.embed(content),
                tags=["session", "autosync"],
                scene=classify_scene(content),
                device=store.device_name,
                migration=default_migration(content),
                kind="",
            )
            with store.transaction():
                store.add(node)
                build_edges(store, embedder, only_new=node)
                build_entity_edges(store, node)
            added += 1
        out(f"会话采集：新增 {added} 条索引，判重跳过 {dup} 条")
        return added
    except Exception as exc:  # 采集失败绝不阻断同步主流程
        out(f"⚠️ 会话采集失败（不影响同步）：{type(exc).__name__}: {exc}")
        return 0


def run_autosync(store_path: Optional[str] = None, passphrase: Optional[str] = None,
                 out=print) -> int:
    store = MemoryStore(store_path or default_db_path())
    netdisk = store.netdisk
    if not netdisk:
        out("⚠️ 尚未配置云盘通道：请先运行 membridge init")
        return 2
    ingest_new_sessions(store, out)  # v0.33.2：先采集新会话，再搬运
    _folder_round(netdisk, out, store.path)
    # v0.30.3：通道密钥压过一切本机历史（显式参数除外）。
    # 事故链（同一个病连修两次还没修干净）：
    #   v0.29.1 把保险库从链首挪到链尾 —— 修好了「init 时设过保险库口令」的机器，
    #   但把 MEMBRIDGE_PASSPHRASE 留在前面，于是「迁移时设过环境变量」的机器照旧翻车
    #   （真机 2026-10-03：环境变量 21 字符盖住通道密钥，自动任务发包他端解不开）。
    # 根因没被修掉：链序把「本机历史」放在「跨设备一致性」之上。
    # 通道密钥就躺在通道目录里，每台设备读同一通道自然拿到同一把钥匙——
    # 零配置即跨设备一致，这是唯一能让「装了就能通」成立的东西。
    # 保险库与环境变量都是本机历史，跨机互不可见，绝不该盖住它。
    # 显式参数是当次意图，保留最高优先（老式通道需它）。
    channel_key = _channel.ensure_key(netdisk, create=False)
    vault_p = load_passphrase(store)
    env_p = os.environ.get("MEMBRIDGE_PASSPHRASE")
    pass_ = passphrase or channel_key or env_p or vault_p
    if channel_key:
        # 通道密钥在场时，任何本机历史口令都被忽略——只提示一次，不静默。
        for label, other in (("保险库", vault_p), ("环境变量", env_p)):
            if other and other != channel_key:
                out(
                    "⚠️ 本机%s与通道密钥不一致：自动同步一律用通道密钥"
                    "（它随通道走，跨设备才能解开）。本机%s已被忽略。" % (label, label)
                )
    if not pass_:
        # 老式通道且无保险库：维持 v0.17 兜底——此时才允许创建通道密钥
        pass_ = _channel.ensure_key(netdisk)
    if not pass_:
        out("⚠️ 尚未设置自动同步口令：请运行 membridge init 一次性设置")
        return 2

    tr = FolderTransport(netdisk, store)
    # 与 CLI 手动同步（cli.py 的 sync / fetch 路径）同一约定：按环境选最优嵌入器。
    # v0.26.1 修复：此前硬编码 HashingEmbedder，OpenAI 环境下自动同步会被
    # 接收端以 embedder_mismatch 静默拒收（不报错、只跳过，最难察觉）
    delta = dss.delta_unsent(
        store, tr._published_fps(),
        embedder_info=embedder_identity(capabilities.best_embedder()),
    )
    published = 0
    routine_sent = False
    if delta.nodes:
        important, routine = _split_by_importance(delta)
        last_h = _hours_since_last_publish(store)
        if important:
            out(f"检测到 {len(important)} 条重要记忆：立即上云")
            path = tr.publish(passphrase=pass_, delta=_subset_delta(delta, important))
            published += 1 if path else 0
        # v0.34.1：普通记忆独立判断批量条件（原为 elif，同轮有重要记忆就被挤掉、永远发不出）
        if routine and (len(routine) >= ROUTINE_BATCH or last_h >= ROUTINE_MAX_DELAY_HOURS):
            out(f"普通记忆 {len(routine)} 条，达到批量条件（≥{ROUTINE_BATCH} 条或 ≥24h）：批量上云")
            rpath = tr.publish(passphrase=pass_, delta=_subset_delta(delta, routine))
            if rpath:
                published += 1
                routine_sent = True
        elif routine:
            out(f"普通记忆 {len(routine)} 条未达批量条件（≥{ROUTINE_BATCH} 条或 ≥24h），暂缓")
    else:
        out("没有需要发布的新记忆")

    result = tr.fetch(passphrase=pass_)
    for fn, src, r in result["applied"]:
        if r.get("rejected"):
            out(f"⚠️ 拒绝来自 {src} 的差分包：嵌入器不一致（见 RFC §4）")
            continue
        out(f"已取回 {src} 的记忆：新增 {r['nodes_added']} 条")
    if tr.channel_status == "mismatch":
        out("⚠️ 通道身份不一致：本机通道 ID 与云盘身份证（channel.json）不符，"
            "疑似与其他设备分裂到了不同通道——运行 membridge channel 查看")
    out(f"自动同步完成（发布 {published} 个差分包）")
    # v0.34.1：只在真正发布普通包时刷新 last_publish_at——空转或仅发重要包不再重置 24h 计时
    if routine_sent:
        with store.transaction():
            store._set_meta(LAST_PUBLISH_KEY, str(time.time()))
    store.close()
    return 0
