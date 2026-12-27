"""硬档案槽位表 + 结构化事件流水（v0.34.0）。

判定标准（场景无关，工作/生活/求职通用；满足任意两条即进槽位表）：
  1. 跨会话复用：换一次对话或换一台电脑后仍会用到；
  2. 错漏代价高：记错或漏记会导致误判、误办、逾期或不可逆损失；
  3. 有限可枚举：是固定字段、账号、口径、路径、版本，不是叙述性过程；
  4. 一次确认长期有效：由用户确认一次即可，不需每轮靠 AI 重新推断。
不满足的（叙述过程、一次性对话、可从原件/邮箱/官网回查的内容）一律不进库，
仍由 session_ingest 的一行索引负责定位——不靠 AI 临场判断"这条重不重要"。

两层结构化写入：
- 硬档案槽位：按场景分组的固定 key，改一次、每轮照表核对，跨设备自动继承；
- 事件流水：append-only 一行一条固定字段，批量导入回执也不存对话正文。

架构约束：核心零依赖（仅标准库）；内容冻结（只新增节点，绝不改写既有记忆）；
PAMS 出口门控（与 add 同一套 classify_scene / default_migration）。
"""

from __future__ import annotations

import csv
import re
from collections import OrderedDict
from json import dumps
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from . import capabilities
from .embeddings import embedder_identity
from .node import MemoryNode
from .privacy import classify_scene, default_migration
from .san import build_edges, build_entity_edges

SLOT_PREFIX = "【硬档案槽位】"
LEDGER_PREFIX = "【事件流水】"
SLOT_RE = re.compile(r"^【硬档案槽位】([A-Za-z0-9_-]+)=(.*)$", re.S)
LEDGER_SEP = " | "

# 场景无关的预置槽位表：按场景分组，键名有限可枚举，值由用户一次性确认。
# 任意场景都可以 slots set <自定义key> <value> 扩展，不锁死在这张表内。
DEFAULT_SLOTS: "OrderedDict[str, Tuple[str, str]]" = OrderedDict([
    # 身份与联系（所有场景共用）
    ("name", ("identity", "姓名")),
    ("phone", ("identity", "电话")),
    ("primary_email", ("identity", "主邮箱")),
    ("id_number", ("identity", "证件号")),
    ("city", ("identity", "常驻城市")),
    # 求职投递（job）
    ("resume_email", ("job", "简历主邮箱")),
    ("apply_email", ("job", "专用投递邮箱")),
    ("degree", ("job", "学历与届别")),
    ("major", ("job", "专业")),
    ("english", ("job", "英语水平")),
    ("target_cities", ("job", "目标城市")),
    ("resume_version", ("job", "定版简历版本")),
    ("stars", ("job", "GitHub星数口径")),
    # 工作业务（work）
    ("employer", ("work", "单位/雇主")),
    ("department", ("work", "部门/班组")),
    ("role", ("work", "岗位/职务")),
    ("data_path", ("work", "权威数据路径")),
    ("rule_version", ("work", "当前规则版本")),
    ("deadline", ("work", "关键截止")),
    ("delivery_dir", ("work", "交付目录")),
    # 生活家庭（life）
    ("family", ("life", "家庭成员")),
    ("address", ("life", "住址")),
    ("emergency_contact", ("life", "紧急联系人")),
    ("health_note", ("life", "健康/用药约束")),
    ("subscription", ("life", "固定订阅/账单")),
    # 财务口径（finance）
    ("currency", ("finance", "币种")),
    ("budget", ("finance", "预算口径")),
    ("invoice_info", ("finance", "开票信息")),
])

SCENES: Tuple[str, ...] = ("identity", "job", "work", "life", "finance", "custom")

# 通用事件流水字段：一条一行，适配投递/审批/报账/缴费/预约等所有场景。
LEDGER_FIELDS: Tuple[str, ...] = (
    "日期", "场景", "主体", "事项", "渠道", "账号邮箱", "版本附件", "状态", "回执",
)

CSV_ALIASES: Dict[str, Tuple[str, ...]] = {
    "日期": ("日期", "投递日期", "date", "apply_date"),
    "场景": ("场景", "分类", "scene", "category"),
    "主体": ("主体", "公司", "单位", "名称", "company", "subject"),
    "事项": ("事项", "岗位", "职位", "内容", "role", "position", "item"),
    "渠道": ("渠道", "平台", "入口", "channel", "source"),
    "账号邮箱": ("账号邮箱", "投递邮箱", "邮箱", "账号", "email", "apply_email"),
    "版本附件": ("版本附件", "简历版本", "附件版本", "resume", "resume_version"),
    "状态": ("状态", "投递状态", "status"),
    "回执": ("回执", "回执编号", "备注", "receipt", "note"),
}


def slot_line(key: str, value: str) -> str:
    return f"{SLOT_PREFIX}{key}={value.strip()}"


def parse_slot(content: str) -> Optional[Tuple[str, str]]:
    m = SLOT_RE.match(content or "")
    if not m:
        return None
    return m.group(1), m.group(2).strip()


def ledger_line(fields: Dict[str, str]) -> str:
    return LEDGER_PREFIX + LEDGER_SEP.join(
        str(fields.get(k, "") or "").strip().replace("\n", " ") for k in LEDGER_FIELDS
    )


def parse_ledger(content: str) -> Optional[Dict[str, str]]:
    if not (content or "").startswith(LEDGER_PREFIX):
        return None
    body = content[len(LEDGER_PREFIX):]
    parts = [p.strip() for p in body.split(LEDGER_SEP)]
    if len(parts) < len(LEDGER_FIELDS):
        parts += [""] * (len(LEDGER_FIELDS) - len(parts))
    return dict(zip(LEDGER_FIELDS, parts[:len(LEDGER_FIELDS)]))


def current_slots(store) -> Dict[str, str]:
    """按 created_at 倒序取每个槽位的最新值；只读，不改写任何节点。"""
    rows = store.conn.execute(
        "SELECT content FROM nodes WHERE content LIKE ? ORDER BY created_at DESC, node_id DESC",
        (SLOT_PREFIX + "%",),
    ).fetchall()
    out: Dict[str, str] = {}
    for (content,) in rows:
        parsed = parse_slot(content)
        if parsed and parsed[0] not in out:
            out[parsed[0]] = parsed[1]
    return out


def slot_scenes(store) -> Dict[str, str]:
    """每个槽位所属场景：预置键取表，自定义键取写入时的 scene:<场景> 标签。"""
    rows = store.conn.execute(
        "SELECT content, tags FROM nodes WHERE content LIKE ? "
        "ORDER BY created_at DESC, node_id DESC",
        (SLOT_PREFIX + "%",),
    ).fetchall()
    out: Dict[str, str] = {k: v[0] for k, v in DEFAULT_SLOTS.items()}
    for content, tags in rows:
        parsed = parse_slot(content)
        if not parsed:
            continue
        key = parsed[0]
        if key not in DEFAULT_SLOTS and key not in out:
            m = re.search(r"scene:([A-Za-z0-9_-]+)", tags or "")
            out[key] = m.group(1) if m else "custom"
    return out


def ledger_rows(store) -> List[Dict[str, str]]:
    """按 created_at 倒序解析全部事件流水；只读。"""
    rows = store.conn.execute(
        "SELECT content FROM nodes WHERE content LIKE ? ORDER BY created_at DESC, node_id DESC",
        (LEDGER_PREFIX + "%",),
    ).fetchall()
    return [r for (content,) in rows if (r := parse_ledger(content)) is not None]


def append_node(store, embedder, content: str, tags: List[str]) -> bool:
    """与 cmd_add 同一套写库约定；内容精确判重、只新增不改写，返回是否新增。"""
    if store.conn.execute("SELECT 1 FROM nodes WHERE content = ?", (content,)).fetchone():
        return False
    node = MemoryNode(
        content=content,
        embedding=embedder.embed(content),
        tags=tags,
        scene=classify_scene(content),
        device=store.device_name,
        migration=default_migration(content),
        kind="fact",
    )
    with store.transaction():
        if not store._get_meta("embedder_id"):
            store._set_meta(
                "embedder_id",
                dumps(embedder_identity(embedder), ensure_ascii=False),
            )
        store.add(node)
        build_edges(store, embedder, only_new=node)
        build_entity_edges(store, node)
    return True


def read_csv(path: str) -> List[Dict[str, str]]:
    """确定性读取 CSV 投递/事件表；列名按别名归一化，缺失列留空。"""
    p = Path(path)
    if not p.is_file():
        raise FileNotFoundError(str(p))
    out: List[Dict[str, str]] = []
    with p.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return out
        norm = {}
        for col in reader.fieldnames:
            key = (col or "").strip().lower()
            for field, aliases in CSV_ALIASES.items():
                if key in tuple(a.lower() for a in aliases):
                    norm[col] = field
                    break
        for row in reader:
            item = {field: "" for field in LEDGER_FIELDS}
            for col, field in norm.items():
                item[field] = (row.get(col) or "").strip()
            if any(item.values()):
                out.append(item)
    return out
