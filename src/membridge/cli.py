"""membridge 命令行入口。

示例：
  membridge add "用户在调试 membridge 的 DSS 同步模块" --tags dev,project
  membridge search "DSS" -k 3
  membridge context "继续早上的推理"
  membridge preload 我的手机
  membridge delta C:/sync/phone.db --out delta.json   # 生成 → 另一设备的差异包
  membridge apply delta.json                          # 并入差异包
  membridge stats
  membridge rebuild-edges                # 全量重建语义关联边（常规 add 只增量建边）
  membridge mcp                                       # 启动 MCP server
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import List, Optional

from . import (capabilities, dss, heat, hook, injection, privacy, registration,
               retrieval, session_ingest, transport)
from .embeddings import HashingEmbedder, embedder_identity
from .node import MemoryNode
from .privacy import classify_scene, default_migration, preload_allowed
from .san import build_edges, build_entity_edges
from .store import MemoryStore, default_db_path


def _utf8_console() -> None:
    """Windows 控制台默认 GBK，统一按 UTF-8 输出中文。"""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8")
            except Exception:  # pragma: no cover
                pass


def _open_store(args: argparse.Namespace) -> MemoryStore:
    return MemoryStore(args.db, device=args.device)


def cmd_add(args: argparse.Namespace) -> int:
    store = _open_store(args)
    embedder = capabilities.best_embedder()
    node = MemoryNode(
        content=args.text,
        embedding=embedder.embed(args.text),
        tags=[t.strip() for t in (args.tags or "").split(",") if t.strip()],
        scene=args.scene or classify_scene(args.text),
        device=args.device or store.device_name,
        migration=args.migration or default_migration(args.text),
        kind=(args.kind or "").strip(),
    )
    # v0.8：add + 增量建边单事务提交；只算新节点与既有节点的关联（O(n)）
    with store.transaction():
        if not store._get_meta("embedder_id"):
            store._set_meta("embedder_id", json.dumps(embedder_identity(embedder), ensure_ascii=False))
        store.add(node)
        new_edges = build_edges(store, embedder, only_new=node)
        # v0.14：确定性锚点边（共享同一代码符号/文件路径/仓库/标签即连边）
        ent_edges = build_entity_edges(store, node)
    extra = f"，其中锚点边 {len(ent_edges)} 条" if ent_edges else ""
    print(f"已记忆 {node.node_id}（场景 {node.scene}，迁移 {node.migration}，"
          f"新增关联边 {len(new_edges)} 条{extra}）")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    store = _open_store(args)
    hits = retrieval.hybrid_search(store, capabilities.best_embedder(), args.query,
                                   k=args.k, scope=getattr(args, "scope", ""))
    if not hits:
        if getattr(args, "scope", ""):
            print("（该范围内暂无相关记忆）")
        else:
            print("（暂无相关记忆——已记入缺口，membridge doctor 可查看）")
        return 0
    # v0.30 证据计数（proof count）：只出现在**给人看**的 search 输出里，
    # 不进注入块——注入块多一个字都是常驻 token 开销，省 token 原则优先。
    counts = store.evidence_counts([n.node_id for n, _ in hits])
    for i, (n, s) in enumerate(hits, 1):
        kind_tag = f"[{n.kind}] " if n.kind else ""
        ev = counts.get(n.node_id, 0)
        ev_tag = f" · 被 {ev} 条记忆引用" if ev else ""
        print(f"[{i}]（相关度 {s:.3f}）{kind_tag}{n.content}{ev_tag}")
    return 0


def cmd_context(args: argparse.Namespace) -> int:
    store = _open_store(args)
    hits = retrieval.search_with_reasons(
        store, capabilities.best_embedder(), args.query,
        k=args.k, scope=getattr(args, "scope", ""),
    )
    # v0.14：注入时标注极短召回理由，便于判断该不该信这条记忆
    reasons = {n.node_id: why for n, _, why in hits}
    # v0.15：工作台恒定注入——交接卡是状态声明，不走相关性检索；
    # 工作台已含最新交接卡，检索命中里去重避免同一条出现两次
    from .handoff import workbench, workbench_block

    wb = workbench_block(store)
    active = workbench(store)
    nodes = [n for n, _, _ in hits
             if not (active and n.node_id == active.node_id)]
    print(injection.serialize(nodes, reasons=reasons, workbench=wb))
    return 0


def cmd_handoff(args: argparse.Namespace) -> int:  # noqa: ARG001
    """查看当前工作台：最新交接卡的原文与生效状态（取代是推导出来的）。"""
    from .handoff import (HANDOFF_STALE_HOURS, age_hours, latest_handoff,
                          summary, TEMPLATE)

    store = _open_store(args)
    card = latest_handoff(store)
    if card is None:
        print("还没有交接卡——任务告一段落、上下文将满、或要切换设备前，"
              "把这一阶段写成一张：")
        print()
        print(f'membridge add "{TEMPLATE}" --kind handover')
        print()
        print("新卡自动取代旧卡；交接卡的正文永远保持原文，不会被改写。")
        return 0
    hours = age_hours(card)
    if hours > HANDOFF_STALE_HOURS:
        print(f"⚠️ 最新交接卡已过期（{hours / 24:.0f} 天前，来自 {card.device}）"
              "——过期工作台不再恒定注入，只走检索：")
    else:
        print(f"当前工作台（{hours:.1f} 小时前，来自 {card.device}）：")
    print()
    print(card.content)
    print()
    print(f"摘要：{summary(card)}")
    return 0


def cmd_handoff_hint(args: argparse.Namespace) -> int:  # noqa: ARG001
    """打印可粘贴进宿主指令文件的常驻交接提示（自愿启用，本工具不代写）。"""
    from .handoff import handoff_hint

    print("把下面这一段，粘贴进你 AI 助手的常驻指令文件即可：")
    print("（Claude Code → CLAUDE.md；Codex / 通用 → AGENTS.md；Cursor → 规则文件）")
    print()
    print(handoff_hint())
    return 0


def cmd_hook(args: argparse.Namespace) -> int:
    """钩子：闲时预热、对话时零阻塞读缓存（v0.32）。"""
    if args.install or args.uninstall or args.status:
        paths = hook.platform_paths(args.settings)
        if not paths:
            print("没探测到任何宿主配置——可用 --settings <配置路径> 指定")
            return 2
        if args.install:
            ev = {"session": ("SessionStart",), "prompt": ("UserPromptSubmit",),
                  "both": hook.EVENTS}[args.events]
            lines = hook.install(paths, dry_run=args.dry_run, events=ev)
        elif args.uninstall:
            lines = hook.uninstall(paths)
        else:
            lines = hook.status(paths)
        for line in lines:
            print(line)
        if args.install and not args.dry_run:
            print("提示：重开一次会话生效；钩子只读记忆库，不写回。"
                  "先跑一次 membridge hook --warm 把候选池算好。"
                  "摘除用 membridge hook --uninstall")
        return 0
    if args.warm:
        path = hook.warm(_open_store(args), budget=args.budget)
        if not args.quiet:
            print(f"✅ 预热完成：{path}（对话时只读它，毫秒级）")
        return 0
    try:
        cache = hook.load_cache()
        if hook.is_stale(cache):
            hook.spawn_warm()           # 后台补，绝不阻塞这条消息
            if not cache:
                return 0
        block = hook.render(cache, hook.stdin_query(), budget=args.budget, k=args.k)
        return hook.emit(block, as_json=args.json, event=args.event)
    except Exception:
        if args.quiet:      # fail-open：钩子坏掉也不能拦住用户的任务
            return 0
        raise


def cmd_preload(args: argparse.Namespace) -> int:
    store = _open_store(args)
    if getattr(args, "cluster", False):
        cands = heat.preload_cluster(store, allowed=preload_allowed, k=args.k)
        mode = "整簇"
    else:
        cands = heat.preload_candidates(store, allowed=preload_allowed, k=args.k)
        mode = "热度"
    if not cands:
        print("（当前无可预加载的记忆）")
        return 0
    print(f"将向设备「{args.target}」预加载 {len(cands)} 条（{mode}，PAMS 门控已通过）：")
    for n in cands:
        print(f"- {n.content}（热度 {heat.heat(n):.2f}，迁移 {n.migration}）")
    return 0


def _safe_delta_file(p: str, *, for_write: bool,
                     allowed_bases: Optional[List[str]] = None) -> str:
    """差异包路径校验：禁止 '..' 上跳、必须 .json；写入且提供 allowed_bases 时做包含性校验。"""
    raw = (p or "").strip()
    if not raw or ".." in raw.replace("\\", "/").split("/"):
        raise SystemExit(f"路径不允许包含 '..' 上跳成分：{raw}")
    norm = os.path.normpath(os.path.abspath(os.path.expanduser(raw)))
    if os.path.splitext(norm)[1].lower() != ".json":
        raise SystemExit(f"差异包必须是 .json 文件：{norm}")
    if for_write and allowed_bases:
        bases = [os.path.realpath(os.path.abspath(b)) for b in allowed_bases]

        def _within(base: str, target: str) -> bool:
            try:
                return os.path.commonpath([base, target]) == base
            except ValueError:
                return False  # Windows 跨盘符无公共父目录：仅该基座不匹配，不影响其他基座

        target = os.path.realpath(norm)
        if not any(_within(b, target) for b in bases):
            raise SystemExit(
                "写入位置必须在记忆库目录或当前目录内（防路径穿越）："
                + " 或 ".join(set(bases))
            )
        if os.path.exists(norm):
            raise SystemExit(f"目标已存在，拒绝覆盖：{norm}")
    elif not for_write and not os.path.isfile(norm):
        raise SystemExit(f"差异包不存在：{norm}")
    return norm


def _seal_manual(payload: str, passphrase: Optional[str], plaintext: bool) -> str:
    """手动搬运（delta --out / 网盘包）时的加封。

    主次关系：**自动派生是默认且是主流**——不给口令时用源码种子派生，各端零输入。
    手动口令是**特定情况下的选择**，不是退路：把记忆拷到移动硬盘、U 盘、离线归档，
    或给一台没装记忆桥的机器解密时用它。这里与 publish/fetch 用同一套信封格式
    （`membridge-delta-enc-v1`），所以同一个口令两边都能读。
    """
    if plaintext:
        return payload
    from . import channel
    from .transport import PassphraseCryptor

    key = passphrase or channel.derive_key()
    cryptor = PassphraseCryptor(key)
    return json.dumps(
        {
            "fmt": transport.ENVELOPE_FMT,
            "salt": cryptor.salt.hex(),
            "token": cryptor.encrypt(payload),
        },
        ensure_ascii=False,
    )


def _unseal_manual(raw: str, passphrase: Optional[str]) -> str:
    """解封手动搬运的差异包：认得密文信封就用口令解，明文 JSON 原样返回。"""
    try:
        env = json.loads(raw)
    except ValueError:
        return raw  # 不是 JSON，原样交给调用方（明文包）
    if not isinstance(env, dict) or env.get("fmt") != transport.ENVELOPE_FMT:
        return raw
    from . import channel
    from .transport import PassphraseCryptor

    key = passphrase or channel.derive_key()
    try:
        return PassphraseCryptor(key, salt=bytes.fromhex(env["salt"])).decrypt(
            env["token"]
        )
    except Exception as exc:
        raise SystemExit(
            "解密失败：该差异包是用口令加密的，本次用的口令不对。\n"
            "  · 搬运时给了口令 → 取回时要传同一个：--passphrase 你的口令\n"
            "  · 没给口令（自动派生）→ 本机源码须与发送端为同一份（派生值一致）\n"
            f"  · 底层错误：{exc}"
        )


def cmd_delta(args: argparse.Namespace) -> int:
    local = _open_store(args)
    remote = MemoryStore(args.remote_db)
    delta = dss.compute_delta(local, remote)
    payload = delta.to_json()
    full = json.dumps([n.to_dict() for n in local.all_nodes()], ensure_ascii=False)
    body = _seal_manual(payload, getattr(args, "passphrase", None),
                        getattr(args, "plaintext", False))
    if args.out:
        out_path = _safe_delta_file(
            args.out, for_write=True,
            allowed_bases=[os.path.dirname(os.path.abspath(local.path)), os.getcwd()],
        )
        Path(out_path).write_text(body, encoding="utf-8")
        enc = "（已加密）" if body is not payload else "（明文）"
        print(f"差异包已写入 {out_path} {enc}")
    else:
        print(body)
    ratio = (len(payload) / len(full) * 100) if full else 0.0
    print(
        f"节点 {len(delta.nodes)} 条，边 {len(delta.edges)} 条；"
        f"载荷 {len(payload)} 字节，为全量同步（{len(full)} 字节）的 {ratio:.1f}%"
    )
    return 0


def cmd_apply(args: argparse.Namespace) -> int:
    store = _open_store(args)
    in_path = os.path.normpath(_safe_delta_file(args.file, for_write=False))
    with open(in_path, "r", encoding="utf-8") as f:
        raw = f.read()
    body = _unseal_manual(raw, getattr(args, "passphrase", None))
    delta = dss.Delta.from_json(body)
    result = dss.apply_delta(store, delta)
    if result.get("rejected"):
        print(f"已拒绝该差异包：嵌入器不一致"
              f"（本库 {result.get('local_fp')} / 来包 {result.get('incoming_fp')}）——"
              f"两端必须使用同一嵌入模型")
        return 2
    print(
        f"来自 {delta.from_device} 的差异包已并入：新增节点 {result['nodes_added']}，"
        f"指纹去重跳过 {result['nodes_skipped']}，应用边 {result['edges_applied']}"
    )
    return 0


def _resolve_passphrase(
    args: argparse.Namespace, root: Optional[str] = None, create: bool = True
) -> Optional[str]:
    """命令行 > 通道密钥 > 环境变量（v0.30.3：通道密钥压过本机历史）。

    v0.17 是「命令行 > 环境变量 > 通道密钥」——把本机历史放在跨设备一致性
    之上，真机后果是同一通道里发出两种钥匙的包，他端「时好时坏」（2026-09-28
    保险库那次、2026-10-03 环境变量那次，同一个病）。通道密钥就躺在通道目录里，
    每台设备读同一通道自然拿到同一把钥匙，零配置即一致——它必须压过一切
    本机历史，才有「装了就能通」。

    显式 --passphrase 仍是当次意图，最高优先（老式无密钥通道靠它）。
    create=False 用于取回侧：通道里本就没有密钥时不新建。
    """
    from . import channel

    if getattr(args, "passphrase", None):
        return args.passphrase
    if not root or getattr(args, "plaintext", False):
        return None  # 显式明文 = 明确放弃加密，此时不再生成/使用通道密钥
    try:
        key = channel.ensure_key(root, create=create)
    except OSError:
        key = None
    if key:
        return key
    # 老式通道（无 channel.key）才回落到本机历史
    p = os.environ.get("MEMBRIDGE_PASSPHRASE")
    if p:
        _note_env_shadow(args, root, p)
    return p


def _note_env_shadow(
    args: argparse.Namespace, root: Optional[str], passphrase: str
) -> None:
    """诊断（v0.27.1）：环境变量盖住通道密钥时，一句话点明根因。

    优先级不动——显式口令 = 用户要严格端到端，v0.17 契约如此。问题在于环境变量
    常是迁移后忘了清的旧口令：它一盖住通道密钥，取回侧只会报「口令不匹配」，
    而 show-passphrase 显示的正是那个错口令，用户查不出根因。只在两者不一致时
    提示一句，且只打指纹、不打印口令本体。
    """
    if getattr(args, "passphrase", None) or not root:
        return  # 显式 --passphrase 是当次意图，不算"被环境变量盖住"
    from . import channel

    try:
        key = channel.ensure_key(root, create=False)  # 只读不建，不碰老通道
    except OSError:
        return
    if key and key != passphrase:
        print(
            "⚠️ 环境变量 MEMBRIDGE_PASSPHRASE（指纹 …"
            f"{channel.key_fingerprint(passphrase)}）盖住了通道密钥（指纹 …"
            f"{channel.key_fingerprint(key)}），本次按环境变量加解密。"
            "若报「口令不匹配」，清掉它重跑即可："
            "env -u MEMBRIDGE_PASSPHRASE <原命令>"
        )


def cmd_publish(args: argparse.Namespace) -> int:
    store = _open_store(args)
    passphrase = _resolve_passphrase(args, args.dir)
    if not passphrase and not args.plaintext:
        print("出于隐私安全，写入网盘默认必须加密：请加 --passphrase <口令>，"
              "或设置环境变量 MEMBRIDGE_PASSPHRASE，"
              "或显式加 --plaintext 放弃加密（不推荐）。")
        return 2
    tr = transport.FolderTransport(args.dir, store)
    try:
        path = tr.publish(
            passphrase=passphrase,
            plaintext=args.plaintext,
            embedder_info=embedder_identity(capabilities.best_embedder()),
            force=getattr(args, "force", False),
        )
    except ImportError as exc:
        print(str(exc))
        return 2
    if path is None:
        print("没有需要发布的新记忆。")
        if not getattr(args, "force", False):
            print("（若云盘侧差分包已丢失，可加 --force 重发全量）")
    else:
        print(f"差分包已写入通道：{path}")
    if tr.channel_status == "mismatch":
        print("⚠️ 通道身份不一致：本机记录的通道 ID 与云盘里的身份证不符"
              "（疑似通道分裂，运行 membridge channel 查看详情）")
    return 0


# 与 transport.py 三处 skipped.append 的字面保持一致（v0.33）
_NORMAL_SKIP_PREFIXES = ("自己发布的包", "重复包", "已被上次 fetch 归档")


def classify_skips(skipped) -> tuple:
    """把「跳过 N 个」拆成正常 / 异常两类，纯展示层、不改同步行为。

    真机事故（2026-11-08）：`sync` 报「取回 0 条、跳过 46 个」被误读成同步
    故障，实际是 45 个已归档包 + 1 个本机自发包。一行汇总分不清这两类，
    于是「没有新东西可收」看起来像「东西丢了」。
    """
    normal, abnormal = [], []
    for item in skipped or []:
        (normal if item[1].startswith(_NORMAL_SKIP_PREFIXES)
         else abnormal).append(item)
    return normal, abnormal


def cmd_fetch(args: argparse.Namespace) -> int:
    store = _open_store(args)
    tr = transport.FolderTransport(args.dir, store)
    result = tr.fetch(passphrase=getattr(args, "passphrase", None))
    for fn, src, r in result["applied"]:
        if r.get("rejected"):
            print(f"已拒绝来自 {src} 的差分包 {fn}：嵌入器不一致"
                  f"（本库 {r.get('local_fp')} / 来包 {r.get('incoming_fp')}）——"
                  f"两端必须使用同一嵌入模型，见 docs/RFC-001-architecture.md §4")
            continue
        print(f"已并入来自 {src} 的差分包 {fn}："
              f"新增节点 {r['nodes_added']}，去重跳过 {r['nodes_skipped']}，应用边 {r['edges_applied']}")
    normal, abnormal = classify_skips(result["skipped"])
    for fn, reason in abnormal:
        print(f"⚠️ 跳过（异常）{fn}：{reason}")
    if normal:
        print(f"跳过 {len(normal)} 个（正常：已归档/自发/重复），无需处理。")
    for fn, reason in result.get("errors", []):
        print(f"环境错误 {fn}（包已保留，下次 fetch 自动重试）：{reason}")
    if not result["applied"] and not result["skipped"] and not result.get("errors"):
        print("通道中暂无新差分包。")
    if tr.channel_status == "mismatch":
        print("⚠️ 通道身份不一致：本机记录的通道 ID 与云盘里的身份证不符"
              "（疑似通道分裂，运行 membridge channel 查看详情）")
    return 0


def _fill_dir_from_netdisk(args: argparse.Namespace) -> bool:
    """v0.22：--dir 省略时回落到本机已配置的通道目录，免去每次敲长路径。

    老行为一字不变——显式给了 --dir 就直接通过，不读库、不改动任何东西。
    返回 False 表示既没给 --dir 也没有已配置通道（此时调用方应 return 2）。
    """
    if getattr(args, "dir", None):
        return True
    store = _open_store(args)
    try:
        if not store.netdisk:
            print("尚未配置云盘通道：请先运行 membridge init，或用 --dir 指定同步文件夹。")
            return False
        args.dir = store.netdisk
        return True
    finally:
        store.close()


def _package_sync(args: argparse.Namespace) -> int:
    """包级双向同步：先取回他端记忆，再发布本机新记忆（v0.17 原逻辑）。"""
    if not _fill_dir_from_netdisk(args):
        return 2
    store = _open_store(args)
    passphrase = _resolve_passphrase(args, args.dir)
    tr = transport.FolderTransport(args.dir, store)
    # 取回侧不传口令：由库层按「派生值 → 通道目录旧钥匙」候选序列自行解析
    # （v0.31.1：显式 --passphrase 仍是严格单钥，只在用户真的传了时才生效）
    result = tr.fetch(passphrase=getattr(args, "passphrase", None))
    got = sum(r.get("nodes_added", 0) for _, _, r in result["applied"] if not r.get("rejected"))
    rejected = sum(1 for _, _, r in result["applied"] if r.get("rejected"))
    try:
        path = tr.publish(
            passphrase=passphrase,
            plaintext=args.plaintext,
            embedder_info=embedder_identity(capabilities.best_embedder()),
        )
    except (ValueError, ImportError) as exc:
        print(str(exc))
        return 2
    normal, abnormal = classify_skips(result["skipped"])
    skip_txt = ""
    if normal:
        skip_txt += f"，正常跳过 {len(normal)} 个（已归档/自发/重复）"
    if abnormal:
        skip_txt += f"，⚠️ 异常跳过 {len(abnormal)} 个（口令或包损坏）"
    print(
        f"sync：取回 {got} 条新记忆，发布 {'1 个差分包' if path else '无新内容'}"
        + (f"，拒绝 {rejected} 个嵌入器不一致的包" if rejected else "")
        + skip_txt
    )
    # v0.29.1 逐包明细 + v0.33 汇总分类：异常项仍逐包现形，正常项不再
    # 与「口令不匹配」混成一个数字（真机 2026-09-28：531 条大包卡 8 天）。
    for fn, reason in abnormal:
        print(f"⚠️ 他端包未能取回 {fn}：{reason}")
    if abnormal:
        print("提示：口令优先级 --passphrase > MEMBRIDGE_PASSPHRASE > 通道派生密钥；"
              "发布端与接收端须用同一把钥匙。")
    if got == 0 and normal and not abnormal:
        print("说明：取回 0 条是通道里的包都已归档/自发/重复，不是同步故障；"
              "要找「以前做过什么」，先跑 membridge session-ingest --dry-run。")
    for fn, reason in result.get("errors", []):
        print(f"⚠️ 环境错误 {fn}（包已保留，下次 sync 自动重试）：{reason}")
    if tr.channel_status == "mismatch":
        print("⚠️ 通道身份不一致：本机记录的通道 ID 与云盘里的身份证不符"
              "（疑似通道分裂，运行 membridge channel 查看详情）")
    return 0


def _netdisk_state_path(args: argparse.Namespace) -> Path:
    """本机接线状态文件（v0.27：与库同目录，不再放通道目录里）。"""
    from . import netdisk_sync

    return netdisk_sync.state_path(getattr(args, "db", None))


def _load_netdisk_state(args: argparse.Namespace) -> Optional[dict]:
    """接线状态按网盘分家登记：{provider: {remote_path, local_dir}}。

    读不到本机文件时回落读通道里的老位置并迁回本机（v0.27）；v0.18 旧格式
    （扁平 {"remote_path": ...}）按 OneDrive 兼容读入。
    """
    from . import netdisk_sync

    return netdisk_sync.load_state(
        getattr(args, "db", None), getattr(args, "dir", None)) or None


def _netdisk_round(args: argparse.Namespace) -> bool:
    """文件夹级双向一轮（每家已接网盘各跑一次）；未接线给可读原因。"""
    from . import netdisk_sync

    state = _load_netdisk_state(args)
    if not state:
        print("网盘未接线：先跑 membridge netdisk-connect --dir <本目录> 完成三步接线")
        return False
    ok_all = True
    # 主通道先跑（v0.20）：primary 在前，备胎殿后
    ordered = sorted(state.items(),
                     key=lambda kv: 0 if kv[1].get("role") == "primary" else 1)
    for provider, conf in ordered:
        ok, detail = netdisk_sync.bisync(
            args.dir, conf["remote_path"], provider=provider)
        role = conf.get("role", "")
        print(f"网盘双向{'（主通道）' if role == 'primary' else '（备胎）' if role == 'backup' else ''}："
              f"{detail}")
        ok_all = ok_all and ok
    return ok_all


def cmd_sync(args: argparse.Namespace) -> int:
    """一键双向同步（v0.17）：先取回他端记忆，再发布本机新记忆。

    各端同一条命令、同一节奏——网页 / 手机 / PC 无需计划任务也能对齐，
    这是「各平台各端共享记忆」真正兑现的那一步。
    v0.18：加 --netdisk 时，先跑网盘文件夹级双向，再跑包级同步。
    v0.23.1：--netdisk 轮也要先回落 --dir（此前省略 --dir 时网盘轮拿不到目录直接崩）。
    """
    if getattr(args, "netdisk", False):
        if not _fill_dir_from_netdisk(args):
            return 2
        if not _netdisk_round(args):
            return 2
    return _package_sync(args)


def cmd_netdisk_status(args: argparse.Namespace) -> int:
    """网盘三端直达体检（v0.18；v0.19 双网盘）。"""
    from . import netdisk_sync

    if not _fill_dir_from_netdisk(args):
        return 2
    lines = netdisk_sync.status(args.dir)
    for line in lines:
        print(line)
    state = _load_netdisk_state(args) if args.dir else None
    if state:
        for provider, conf in state.items():
            role = conf.get("role", "")
            role_txt = f"，{'主通道' if role == 'primary' else '备胎'}" if role else ""
            print(f"本机接线状态：{provider} 已接线 → {conf['remote_path']}{role_txt}")
    elif any("桌面客户端直连" in ln for ln in lines):
        # v0.22：靠本机网盘客户端同步的不算故障，别让用户误以为通道没配好
        print("本机接线状态：未用 rclone 接线（通道目录已由本机云盘客户端直接同步，无需接线）")
    else:
        print("本机接线状态：未接线")
    return 0


def _share_wiring(args: argparse.Namespace, store, entry: Optional[dict]) -> None:
    """把这次接好的这家网盘写进通道里的接线描述（v0.27；只写一次 + 凭据加密）。

    其他端 init 时读到它就能自动接上，不必各自再配一遍。写者唯一 = 本机：
    如果描述已由别的设备写下，本机只读、绝不覆盖（这就是「只写一次」）。
    """
    from . import netdisk_sync

    if not entry:
        return
    _status, note = netdisk_sync.share_wiring(
        args.dir, {args.provider: entry}, device=store.device_name,
        passphrase=netdisk_sync.wiring_passphrase(
            args.dir, getattr(args, "passphrase", None), create=True),
        channel_id=store.channel_id or "")
    if note:
        print(note)


def cmd_netdisk_connect(args: argparse.Namespace) -> int:
    """三步接线：rclone 就位 → 授权 → 首次拉取（v0.18；v0.19 双网盘）。

    PC / Mac 已有网盘客户端时自动走捷径：直接指向本机云盘目录。
    建议两家各接一次：OneDrive 主通道 + 坚果云共享桥（网页/手机平板 ↔ PC）。
    """
    from . import netdisk_sync

    token = args.paste_token
    if token and os.path.isfile(token):
        token = Path(token).read_text(encoding="utf-8").strip()
    webdav_pass = args.webdav_pass
    if webdav_pass and os.path.isfile(webdav_pass):
        webdav_pass = Path(webdav_pass).read_text(encoding="utf-8").strip()
    result = netdisk_sync.connect(
        args.dir, args.remote, provider=args.provider, token=token,
        webdav_user=args.webdav_user, webdav_pass=webdav_pass,
        drive_dir=args.drive_dir,
    )
    print(result["detail"])
    if result["stage"] == "done":
        # 主备分明（v0.20）：缺省坚果云=主通道，OneDrive=备胎（顶上用，不是淘汰）
        role = args.role or ("primary" if args.provider == "jianguoyun" else "backup")
        netdisk_sync.record_state(args.dir, args.provider, args.remote, role,
                                  db_path=args.db)
        store = _open_store(args)
        store.set_netdisk(args.dir)
        print(f"接线完成（{args.provider}，{'主通道' if role == 'primary' else '备胎'}）："
              "以后跑 membridge sync --netdisk 即三端自动双向")
        # v0.27：把这次接好的这家写进通道里的接线描述（只写一次，凭据加密）,
        # 其他端 init 读到即自动接上——「配一次，各端自动」的那一步。
        _share_wiring(args, store, netdisk_sync.wiring_entry(
            args.provider, args.remote, role, webdav_user=args.webdav_user,
            webdav_pass=webdav_pass, token=token))
        return 0
    return 1 if result["stage"] not in ("need-token", "need-credential") else 0


def cmd_netdisk_sync(args: argparse.Namespace) -> int:
    """网盘文件夹级双向 + 包级同步的完整一轮（v0.18）。"""
    if not _fill_dir_from_netdisk(args):
        return 2
    if not _netdisk_round(args):
        return 2
    return _package_sync(args)


def cmd_netdisk_disconnect(args: argparse.Namespace) -> int:
    """撤销网盘接线（v0.18；v0.19 可按家撤销）：删授权段、接线状态与基线标记。"""
    from . import netdisk_sync

    provider = getattr(args, "provider", None)
    removed = netdisk_sync.remove_remote(provider)
    if args.dir:
        state_path = _netdisk_state_path(args)
        state = _load_netdisk_state(args)
        if provider and state and provider in state:
            del state[provider]
            if state:
                state_path.write_text(json.dumps(state, ensure_ascii=False),
                                      encoding="utf-8")
            else:
                state_path.unlink(missing_ok=True)
        elif not provider:
            state_path.unlink(missing_ok=True)
        if not state or provider is None:
            (Path(args.dir) / netdisk_sync._MARKER).unlink(missing_ok=True)
    scope = netdisk_sync._provider(provider)["label"] if provider else "全部网盘"
    print(f"已撤销 {scope} 授权段" if removed else f"本机没有 {scope} 授权段，无需撤销")
    return 0


def cmd_rebuild_edges(args: argparse.Namespace) -> int:
    """全量重建语义关联边（v0.8：常规 add 只增量建边，这里是显式重建出口）。"""
    store = _open_store(args)
    embedder = capabilities.best_embedder()
    with store.transaction():
        added = build_edges(store, embedder, min_weight=args.min_weight)
    print(
        f"全量重建完成：当前 {store.count_edges()} 条关联，"
        f"本次新写 {len(added)} 条（已有且权重未变的边不重写）"
    )
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    store = _open_store(args)
    for key, value in store.stats().items():
        print(f"{key}: {value}")
    return 0


def cmd_schema(args: argparse.Namespace) -> int:
    """容器一致性体检（v0.16）：本端容器清单 / 指纹 / 与对端对账。

    v0.13 只统一了「通道指向哪个云盘」，没统一「容器长什么样」，于是各端
    SQLite 字段与边类型各写各的。本命令把本端容器自述出来，并支持与对端
    导出的清单对账——指纹相同即容器一致。
    """
    import json as _json

    from . import schema as _schema

    store = _open_store(args)
    m = _schema.local_manifest(store)
    if getattr(args, "json", False):
        print(_json.dumps(m, ensure_ascii=False, indent=2))
        return 0

    print(f"本端设备: {m['device']}")
    print(f"容器版本: {m['schema_version']}")
    print(f"容器指纹: {_schema.manifest_fp(m)}")
    print(f"节点字段 ({len(m['node_fields'])}): {', '.join(m['node_fields'])}")
    print(f"边字段 ({len(m['edge_fields'])}): {', '.join(m['edge_fields'])}")
    print(f"边类型枚举: {', '.join(m['kind_enum'])}")

    peer = getattr(args, "peer", None)
    if not peer:
        print("\n跨端比对：在另一端运行 membridge schema --json > peer.json，"
              "带回本端后用 --peer peer.json 对账。")
        return 0

    if not os.path.isfile(peer):
        print(f"⚠️ 对端清单文件不存在: {peer}")
        return 2
    with open(peer, encoding="utf-8") as f:
        remote = _json.load(f)

    lfp, rfp = _schema.manifest_fp(m), _schema.manifest_fp(remote)
    if lfp == rfp:
        print(f"\n✅ 与对端容器一致（指纹 {lfp}）")
        return 0

    # 双向对账：d 是对端更全（本端待补齐），rev 是本端更全（对端待升级）
    d = _schema.diff_manifest(m, remote)
    rev = _schema.diff_manifest(remote, m)
    print(f"\n⚠️ 与对端容器不一致（本端 {lfp} / 对端 {rfp}）")
    for label, dd in (("本端", d), ("对端", rev)):
        gaps = []
        if dd["missing_node_fields"]:
            gaps.append(f"节点字段 {', '.join(dd['missing_node_fields'])}")
        if dd["missing_edge_fields"]:
            gaps.append(f"边字段 {', '.join(dd['missing_edge_fields'])}")
        if dd["missing_kinds"]:
            gaps.append(f"边类型 {', '.join(dd['missing_kinds'])}")
        if gaps:
            print(f"  {label}缺: " + "；".join(gaps))
    print("  处理：落后的一端 fetch 领先端的差分包时会自动对账补齐；"
          "若字段无迁移登记，则该端需升级记忆桥。")
    return 1


def cmd_channel(args: argparse.Namespace) -> int:
    """通道一致性体检（v0.13）：本机通道 / 通道身份证 / 通道内设备是否同一个。

    v0.20：`--move <新目录>` 先迁移通道宿主（复制通道文件 + 更新本机指向），
    再继续体检。差分包 append-only + 内容指纹去重，迁移天然安全——
    不新增状态、不碰记忆内容。
    """
    from . import channel

    store = _open_store(args)
    netdisk = store.netdisk
    if getattr(args, "move", None):
        if not netdisk:
            print("尚未配置云盘通道，无从迁移：请先运行 membridge init。")
            return 2
        import shutil

        new_dir = os.path.abspath(os.path.expanduser(args.move))
        if os.path.realpath(new_dir) != os.path.realpath(netdisk):
            os.makedirs(new_dir, exist_ok=True)
            # 通道文件整体复制（身份证 / 密钥 / 差分包 / 心跳）；身份随文件走，不改写
            for name in os.listdir(netdisk):
                src = os.path.join(netdisk, name)
                dst = os.path.join(new_dir, name)
                if os.path.isdir(src):
                    shutil.copytree(src, dst, dirs_exist_ok=True)
                elif not os.path.exists(dst):
                    shutil.copy2(src, dst)
            store.set_netdisk(new_dir)
            netdisk = new_dir
            print(f"✅ 通道已迁移：{args.move}（通道文件已复制，本机指向已更新；"
                  "其他设备下次同步检测到新宿主即自动跟随）")
        else:
            print("目标目录就是当前通道，无需迁移")
    if not netdisk:
        print("尚未配置云盘通道：请先运行 membridge init。")
        return 2
    print(f"本机通道: {netdisk}")
    print(f"本机通道 ID: {store.channel_id or '（尚未认领，首次同步时自动认领）'}")
    if not os.path.isdir(netdisk):
        print("⚠️ 通道目录不存在（云盘未登录 / 未开启同步 / 路径已变更）——"
              "跨设备同步当前不可用")
        return 1
    # v0.20 可达性提示：宿主是桌面客户端型网盘时，容器 / 网页端够不着
    lowered = netdisk.lower()
    if "onedrive" in lowered or "icloud" in lowered:
        print("ℹ️ 此通道宿主对容器 / 网页端不可达（仅本机桌面客户端）："
              "需要接入请走 gateway，或 membridge channel --move <新目录> "
              "迁到 WebDAV 型网盘（如坚果云）")
    manifest = channel.read_manifest(netdisk)
    if manifest:
        print(f"通道身份证: {manifest['channel_id']}"
              f"（由设备「{manifest.get('creator')}」创建于 {manifest.get('created')}）")
        if store.channel_id and store.channel_id != manifest["channel_id"]:
            print("⚠️ 本机通道 ID 与云盘里的身份证不一致——疑似通道分裂："
                  "本设备与其他设备可能指向了不同的云盘/目录")
        else:
            print("✅ 通道身份一致：本机与其他设备指向同一个通道")
    else:
        print("通道身份证尚未创建（首次发布时自动创建；也可立即 membridge publish）")
    others = channel.peers(netdisk, exclude=store.device_name)
    print(f"通道里出现过的其他设备: {'、'.join(others)}" if others
          else "通道里还没见过其他设备的差分包")
    # v0.17：密钥指纹 + 设备心跳名册——「各端是不是同一条通道」从此一眼可查
    # v0.31：密钥从源码种子派生，不再靠通道目录里的文件流转
    _key = channel.ensure_key(netdisk)
    _mismatch = channel.key_source_mismatch(netdisk)
    print(f"通道密钥: 指纹 {channel.key_fingerprint(_key)}"
          f"——由源码种子确定性派生，各端零输入零复述；要严格端到端时另设 --passphrase")
    if _mismatch:
        print(f"  ⚠️ 通道目录里存着旧密钥（指纹 "
              f"{channel.key_fingerprint(_mismatch)}），与派生值不一致。"
              f"已按**派生值**继续（v0.31.1 起派生值是唯一真理）；"
              f"旧文件只在解旧包时作为备用尝试，不会再盖过派生密钥。"
              f"确认通道内已无旧版客户端后，可把 channel.key 移出通道目录。")
    roster = channel.roster(netdisk)
    if roster:
        print(f"通道内设备（心跳 {len(roster)} 台）：")
        for r in roster:
            tag = "（本机）" if r["device"] == store.device_name else ""
            print(f"  · {r['device']}{tag}｜{r.get('platform', '?')}｜"
                  f"最后活跃 {r.get('last_seen', '?')}｜{r.get('nodes', '?')} 条｜"
                  f"容器 {r.get('container', '?')}")
        fps = {r.get("container") for r in roster if r.get("container")}
        print("✅ 各端容器指纹一致" if len(fps) <= 1
              else f"⚠️ 容器指纹不一致：{'、'.join(sorted(fps))}（各端先跑 membridge schema 对账）")
    else:
        print("通道里还没有设备心跳（任一设备跑一次 membridge sync 即自动登记）")
    warning = channel.channel_warning(store)
    if warning:
        print(f"⚠️ 历史分裂告警（{warning.get('seen')}）："
              f"本机 {warning.get('local')} vs 通道 {warning.get('remote')}")
    # v0.29.1：outbox 积压可见——「时好时坏的共享」先在体检里现形，
    # 不用等某次 sync 的跳过输出（ponytail: 前缀匹配判定他端，设备名撞车时
    # 最多少报一个，不影响正确性；精确归因看 sync/fetch 的逐包原因）。
    outbox_dir = os.path.join(netdisk, "outbox")
    if os.path.isdir(outbox_dir):
        my_prefix = transport._safe_device(store.device_name) + "-"
        backlog = [f for f in os.listdir(outbox_dir)
                   if (f.endswith(".json") or f.endswith(".enc.json"))
                   and not f.startswith(my_prefix)]
        if backlog:
            print(f"📥 通道积压：outbox 有 {len(backlog)} 个他端差分包待取"
                  "——运行 membridge sync 取回；长期取不回的看 fetch 输出里的原因")
    return 0


def cmd_export(args: argparse.Namespace) -> int:
    """导出人类可读的 Markdown 视图（只读渲染，永不回写——内容冻结）。"""
    from .export import render_markdown

    store = _open_store(args)
    text = render_markdown(store)
    if args.out:
        out_path = os.path.normpath(
            os.path.abspath(os.path.expanduser(args.out.strip()))
        )
        if os.path.exists(out_path) and not args.force:
            print(f"目标已存在，拒绝覆盖：{out_path}（确要覆盖请加 --force）")
            return 2
        Path(out_path).write_text(text, encoding="utf-8")
        print(f"已导出 {store.count_nodes()} 条记忆 → {out_path}")
        print("提示：这是只读视图，手工编辑它不会写回记忆库。")
    else:
        print(text)
    return 0


RECALL_HINT = (
    "开始任务前，先用 memory_search（as_context=true）检索与当前任务相关的"
    "跨设备记忆并采用；若返回「本轮不干预」，不要编造记忆。"
)


def cmd_recall_hint(args: argparse.Namespace) -> int:  # noqa: ARG001
    """打印可粘贴进宿主指令文件的常驻召回提示（自愿启用，本工具不代写）。"""
    print("把下面这一行，粘贴进你 AI 助手的常驻指令文件即可：")
    print("（Claude Code → CLAUDE.md；Codex / 通用 → AGENTS.md；Cursor → 规则文件）")
    print()
    print(RECALL_HINT)
    return 0


def cmd_gateway(args: argparse.Namespace) -> int:
    """手机/平板接入网关（路线 A：瘦客户端 + 基站；口令强制，详见 docs/mobile.md）。"""
    import socket

    from .gateway import create_gateway_server, resolve_token, serve_gateway
    from .mcp_server import open_store

    store = open_store(args.db if args.db != default_db_path() else None)
    embedder = capabilities.best_embedder()
    token = resolve_token(store, token_arg=args.token,
                          env_token=os.environ.get("MEMBRIDGE_TOKEN"))
    allow = [p.strip() for p in (args.allow or "").split(",") if p.strip()] or None
    server = create_gateway_server(store, embedder, token,
                                   host=args.host, port=args.port, allow=allow)

    lan_ip = args.host
    if args.host in ("0.0.0.0", "::"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            lan_ip = s.getsockname()[0]
            s.close()
        except OSError:
            lan_ip = "127.0.0.1"
    scheme = "https" if args.cert else "http"
    print(f"记忆桥网关已启动（设备 {store.device_name}）")
    print(f"  手机/平板访问：{scheme}://{lan_ip}:{args.port}")
    print(f"  访问口令：{token}")
    if allow:
        print(f"  IP 白名单：{', '.join(allow)}（其余来源一律 403，口令仍是第一道门）")
    print("  （浏览器打开即内置随身记页面；iOS 快捷指令 / 任意 HTTP 客户端")
    print("    调 /add、/search，鉴权头 Authorization: Bearer <口令>）")
    if not args.cert:
        print("  ⚠️ 当前为明文 HTTP：仅限局域网 / Tailscale 等自持加密网络内使用；")
        print("    跨网可达请改用 --cert/--key 启用 TLS，绝不开公网明文端口")
    try:
        serve_gateway(server, certfile=args.cert, keyfile=args.key)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        store.close()
    return 0


def cmd_gateway_token(args: argparse.Namespace) -> int:
    """显示网关访问口令（首次查看时自动生成并托管，同 show-passphrase 哲学）。"""
    from .gateway import resolve_token
    from .mcp_server import open_store

    store = open_store(args.db if args.db != default_db_path() else None)
    token = resolve_token(store, env_token=os.environ.get("MEMBRIDGE_TOKEN"))
    store.close()
    print("网关访问口令（配置手机快捷指令 / 浏览器页面时使用）：")
    print(token)
    print("\n提示：请勿泄露；泄露后用 membridge gateway --token <新口令> 更换。")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from .mcp_server import main as mcp_main

    mcp_main(
        host=args.host if args.http else None,
        port=args.port if args.http else None,
        transport=args.transport if args.http else "stdio",
    )
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    from .wizard import InitOptions, run_init

    # --db 未显式指定时默认就是 default_db_path()；传 None 让下游走各自的智能默认
    db = args.db if args.db != default_db_path() else None
    return run_init(
        InitOptions(
            db=db,
            device=args.device,
            netdisk_dir=args.netdisk_dir,
            skip_netdisk=args.skip_netdisk,
            no_autosync=args.no_autosync,
            all_mode=args.all,
        )
    )


def cmd_autosync(args: argparse.Namespace) -> int:
    from .sync_agent import run_autosync

    db = args.db if args.db != default_db_path() else None
    return run_autosync(store_path=db, passphrase=args.passphrase)


def cmd_set_passphrase(args: argparse.Namespace) -> int:  # noqa: ARG001
    import getpass

    from .store import default_db_path
    from .vault import save_passphrase, supported

    if not supported():
        print("此平台暂不支持自动同步口令托管（可显式传 --passphrase 手动同步）。")
        return 2
    store = MemoryStore(default_db_path())
    if not store.netdisk:
        print("尚未配置云盘通道：请先运行 membridge init。")
        store.close()
        return 2
    if getattr(args, "clear", False):
        from .vault import clear_passphrase

        clear_passphrase(store)
        print("✅ 已清除本机托管的同步口令：今后与通道内其他设备共用随通道同步的通道密钥。")
        print("（通道里若还有用旧口令加密的存量包，它们会解密失败并保留原位——"
              "想彻底干净，先把旧包取回再执行本命令）")
        store.close()
        return 0
    p1 = getpass.getpass("设置自动同步口令（输入时不显示）: ")
    p2 = getpass.getpass("再输入一次确认: ")
    if not p1 or p1 != p2:
        print("两次输入为空或不一致，未保存。")
        store.close()
        return 2
    save_passphrase(store, p1)
    print("✅ 口令已更新（自动同步立即使用新口令；其他设备取回需改用同一新口令）。")
    store.close()
    return 0


def cmd_show_passphrase(args: argparse.Namespace) -> int:  # noqa: ARG001
    """配对新设备时展示系统托管的同步口令（AI 替用户记住，需要时才看）。"""
    from .store import default_db_path
    from .vault import load_passphrase

    store = MemoryStore(default_db_path())
    key = load_passphrase(store)
    store.close()
    if not key:
        print("尚未配置：请先运行 membridge init。")
        return 2
    if not getattr(args, "reveal", False):
        print(f"本机同步口令已托管（指纹 …{key[-4:]}）。")
        print("需要原文时运行 membridge show-passphrase --reveal——"
              "口令一旦贴进聊天记录就等于泄露给第三方平台，v0.17 起新通道"
              "默认使用随通道同步的通道密钥，通常无需再复述口令。")
        return 0
    print("本机的自动同步口令是（配对新设备时，在对方设备输入同一个）：")
    print(key)
    print("\n提示：请仅在配对新设备时使用，勿泄露给他人。")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:  # noqa: ARG001
    from .doctor import run_doctor

    return run_doctor()


def cmd_lint(args: argparse.Namespace) -> int:
    from .lint import print_report, report_json, run_lint

    store = _open_store(args)
    try:
        report = run_lint(store, stale_days=args.stale_days,
                          fix_structure=args.fix_structure)
    finally:
        store.close()
    if args.json:
        print(report_json(report))
    else:
        print_report(report)
    # 退出码：悬空边 / 凭证泄露算失败，供计划任务与 CI 消费
    return 1 if report["counts"]["errors"] else 0


# v0.29：条目行 = `- ` / `* ` / `+ ` / `1. ` / `1) ` 开头（前导空白忽略）
_BULLET_RE = re.compile(r"(?:[-*+]|\d+[.)])\s+(.+)")


def cmd_import_md(args: argparse.Namespace) -> int:
    """v0.29 确定性导入：把 Markdown/文本日志的条目行批量写进记忆库。

    零 LLM、纯 stdlib 解析（补上 autosync 缺的 Ingest 一环）：
    条目行各成一条记忆；标题/空行/代码块跳过；文件名形如 2026-09-19.md
    时给内容加 `[日期] ` 前缀（条目脱离文件也能自证时间）。逐条按内容
    精确判重，重复导入安全。
    """
    store = _open_store(args)
    embedder = capabilities.best_embedder()
    if not store._get_meta("embedder_id"):
        store._set_meta("embedder_id",
                        json.dumps(embedder_identity(embedder), ensure_ascii=False))

    paths: List[Path] = []
    for raw in args.paths:
        p = Path(raw).expanduser()
        if p.is_dir():
            paths.extend(sorted(list(p.glob("*.md")) + list(p.glob("*.txt"))))
        elif p.is_file():
            paths.append(p)
        else:
            print(f"跳过（不存在）：{raw}")
    if not paths:
        print("没有可导入的文件。")
        return 1

    added = dup = 0
    for p in paths:
        m = re.match(r"(\d{4}-\d{2}-\d{2})", p.name)
        prefix = f"[{m.group(1)}] " if m else ""
        file_added = 0
        in_code = False
        for line in p.read_text(encoding="utf-8", errors="replace").splitlines():
            s = line.strip()
            if s.startswith("```"):
                in_code = not in_code
                continue
            if in_code or not s or s.startswith("#"):
                continue
            bm = _BULLET_RE.match(s)
            if not bm:
                continue
            content = prefix + bm.group(1).strip()
            if len(content) < args.min_len:
                continue
            if store.conn.execute(
                "SELECT 1 FROM nodes WHERE content = ?", (content,)
            ).fetchone():
                dup += 1
                continue
            if not args.dry_run:
                node = MemoryNode(
                    content=content,
                    embedding=embedder.embed(content),
                    tags=[t.strip() for t in (args.tags or "").split(",") if t.strip()],
                    scene=args.scene or classify_scene(content),
                    device=args.device or store.device_name,
                    migration=args.migration or default_migration(content),
                    kind=(args.kind or "").strip(),
                )
                with store.transaction():
                    store.add(node)
                    build_edges(store, embedder, only_new=node)
                    build_entity_edges(store, node)
            added += 1
            file_added += 1
        print(f"  {p.name}: {'[dry] ' if args.dry_run else ''}导入 {file_added} 条")

    print(f"\n合计：导入 {added} 条，判重跳过 {dup} 条"
          + ("（dry-run，未写库）" if args.dry_run else ""))
    if added and not args.dry_run:
        print("下一次自动同步（每 15 分钟）会把其中可上云的条目传出。")
    store.close()
    return 0


def cmd_session_ingest(args: argparse.Namespace) -> int:
    """v0.33 会话索引沉淀：只读扫归档，每个会话写一条一行式索引。

    与 import-md 同一套写库约定：逐条按内容精确判重、隐私词照走 PAMS、
    `--dry-run` 先看后写。只新增节点，不改写任何既有记忆。
    """
    root = (Path(args.projects_dir).expanduser() if args.projects_dir
            else session_ingest.default_projects_dir())
    entries = session_ingest.scan(root, since=args.since or "",
                                  limit=args.limit, max_files=args.max_files)
    if not entries:
        print(f"没有可索引的会话：{root}"
              "（确认 --projects-dir 是否指向会话归档目录）")
        return 1
    store = _open_store(args)
    embedder = capabilities.best_embedder()
    if not store._get_meta("embedder_id"):
        store._set_meta("embedder_id",
                        json.dumps(embedder_identity(embedder), ensure_ascii=False))
    added = dup = 0
    for entry in entries:
        content = session_ingest.index_line(entry)
        if store.conn.execute("SELECT 1 FROM nodes WHERE content = ?",
                              (content,)).fetchone():
            dup += 1
            continue
        if not args.dry_run:
            node = MemoryNode(
                content=content,
                embedding=embedder.embed(content),
                tags=[t.strip() for t in (args.tags or "").split(",") if t.strip()],
                scene=args.scene or classify_scene(content),
                device=args.device or store.device_name,
                migration=args.migration or default_migration(content),
                kind=(args.kind or "").strip(),
            )
            with store.transaction():
                store.add(node)
                build_edges(store, embedder, only_new=node)
                build_entity_edges(store, node)
        added += 1
        if args.verbose:
            print(f"  {'[dry] ' if args.dry_run else ''}{content}")
    print(f"合计：{root} 扫到 {len(entries)} 个会话，"
          f"{'拟写入' if args.dry_run else '已写入'} {added} 条索引，"
          f"判重跳过 {dup} 条")
    if added and not args.dry_run:
        print('下一次 sync 会把可上云的索引传出；查历史先跑 '
              'membridge search "<文件名或任务名>" --scope tag:session')
    store.close()
    return 0


def cmd_slots(args: argparse.Namespace) -> int:
    """v0.34 硬档案槽位表：跨场景按表登记，开工三查照表核对，不靠语义判断。"""
    store = _open_store(args)
    action = (args.action or "show").strip()
    scene = (getattr(args, "scene", "") or "").strip().lower()
    cur = registration.current_slots(store)
    if action == "set":
        key = (args.key or "").strip()
        value = (args.value or "").strip()
        if not key or not value:
            print("用法：membridge slots set <key> <value> [--scene work|life|job|...]")
            store.close()
            return 1
        tag_scene = scene or registration.DEFAULT_SLOTS.get(key, ("custom", ""))[0]
        content = registration.slot_line(key, value)
        tags = ["slot", "slot:" + key, "hard-profile", "scene:" + tag_scene]
        if getattr(args, "dry_run", False):
            print(f"[dry] {content} | {','.join(tags)}")
        else:
            added = registration.append_node(
                store, capabilities.best_embedder(), content, tags)
            print(f"{'已登记' if added else '同值已存在，跳过'} [{tag_scene}] {key} = {value}")
    else:
        scenes = registration.slot_scenes(store)
        keys = [k for k in registration.DEFAULT_SLOTS.keys()] + [
            k for k in cur if k not in registration.DEFAULT_SLOTS]
        if scene:
            keys = [k for k in keys if scenes.get(k, "custom") == scene]
        present = [k for k in keys if cur.get(k)]
        missing = [k for k in keys if not cur.get(k)]
        if action == "check":
            print(f"槽位核对{('（场景 ' + scene + '）') if scene else ''}："
                  f"已登记 {len(present)}/{len(keys)}")
            for k in keys:
                label = registration.DEFAULT_SLOTS[k][1] if k in registration.DEFAULT_SLOTS else "自定义"
                print(f"  {'OK' if cur.get(k) else '--'} [{scenes.get(k, 'custom')}] "
                      f"{k}({label}) = {cur.get(k, '未登记')}")
            if missing:
                print("缺失：" + ", ".join(missing) + "（开工先向用户确认后 slots set）")
            else:
                print("该范围槽位齐全，可直接开工。")
        else:
            for k in keys:
                label = registration.DEFAULT_SLOTS[k][1] if k in registration.DEFAULT_SLOTS else "自定义"
                print(f"[{scenes.get(k, 'custom')}] {k}({label}) = {cur.get(k, '未登记')}")
    store.close()
    return 0


def cmd_ledger(args: argparse.Namespace) -> int:
    """v0.34 结构化事件流水：跨场景 append-only，支持投递/审批/报账批量导入。"""
    store = _open_store(args)
    action = (args.action or "list").strip()
    embedder = capabilities.best_embedder()
    tags = ["ledger", "event"]
    if action == "add":
        fields = {k: getattr(args, k, "") or "" for k in registration.LEDGER_FIELDS}
        if not fields["场景"] and getattr(args, "scene", ""):
            fields["场景"] = args.scene.strip()
        content = registration.ledger_line(fields)
        added = registration.append_node(store, embedder, content, tags)
        print(f"{'已记入流水' if added else '同条已存在，跳过'}：{content}")
    elif action == "import":
        path = args.path or ""
        rows = registration.read_csv(path)
        added = dup = 0
        for fields in rows:
            if registration.append_node(store, embedder,
                                        registration.ledger_line(fields), tags):
                added += 1
            else:
                dup += 1
        print(f"导入 {path}：已写入 {added} 条，判重跳过 {dup} 条")
    else:
        rows = registration.ledger_rows(store)
        total = len(rows)
        subject = getattr(args, "主体", "") or ""
        status = getattr(args, "状态", "") or ""
        scene = (getattr(args, "scene", "") or "").strip().lower()
        if subject:
            rows = [r for r in rows if subject.lower() in r["主体"].lower()]
        if status:
            rows = [r for r in rows if status.lower() in r["状态"].lower()]
        if scene:
            rows = [r for r in rows if scene.lower() in r["场景"].lower()]
        rows = rows[:args.limit]
        for r in rows:
            print(registration.ledger_line(r))
        print(f"合计显示 {len(rows)} 条（总流水 {total} 条）")
    store.close()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    _utf8_console()
    parser = argparse.ArgumentParser(
        prog="membridge",
        description="记忆桥 MemoryBridge — 跨设备、跨平台的 AI 共享记忆层",
    )
    parser.add_argument(
        "--db",
        default=default_db_path(),
        help="记忆库 SQLite 文件路径（默认同 init：环境变量 MEMBRIDGE_DB，"
        "其次 ~/.membridge/memory.db）",
    )
    parser.add_argument("--device", default=None, help="本机设备名（首次使用时写入记忆库）")
    from . import __version__

    parser.add_argument("--version", action="version", version=f"membridge {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("add", help="写入一条记忆")
    p.add_argument("text")
    p.add_argument("--tags", default="", help="逗号分隔标签")
    p.add_argument("--scene", default=None, help="场景域（默认自动分类）")
    p.add_argument("--migration", default=None, help="迁移标签 local/edge/cloud（默认自动判定）")
    p.add_argument("--kind", default="", choices=["", "fact", "procedure", "handover"],
                   help="可选标注：fact 稳定事实 / procedure 试过什么、结果 / "
                        "handover 交接卡（goal/done/failed/next/refs 行前缀约定）")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("search", help="语义检索记忆")
    p.add_argument("query")
    p.add_argument("-k", type=int, default=5)
    p.add_argument("--scope", default="",
                   help="可选范围直达：已知记忆在哪时先过滤再检索"
                        "（如 tag:dev / scene:work / kind:procedure / kind:handover"
                        " / at:7d / at:2026-09 / at:2026-09-01..2026-09-20）")
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("context", help="输出 Path A 记忆上下文块")
    p.add_argument("query")
    p.add_argument("-k", type=int, default=5)
    p.add_argument("--scope", default="",
                   help="可选范围直达：同 search --scope")
    p.set_defaults(func=cmd_context)

    p = sub.add_parser("hook", help="钩子：把注入块自动投递进 agent 上下文（v0.32）")
    p.add_argument("--install", action="store_true", help="幂等写入各平台 hooks 配置")
    p.add_argument("--uninstall", action="store_true", help="只摘除自己那条钩子")
    p.add_argument("--status", action="store_true", help="查看各平台钩子安装状态")
    p.add_argument("--settings", default=None,
                   help="额外指定一个宿主配置路径（自定义宿主）")
    p.add_argument("--dry-run", action="store_true", help="只报告将写入哪些文件")
    p.add_argument("--events", default="both",
                   choices=["session", "prompt", "both"],
                   help="注入时机：session=每会话一次 / prompt=每条消息 / both（默认）")
    p.add_argument("--warm", action="store_true",
                   help="预热：把候选池+常驻块算好落盘（闲时/开机跑一次）")
    p.add_argument("--json", action="store_true",
                   help="输出 hookSpecificOutput.additionalContext 结构（只认 JSON 的宿主）")
    p.add_argument("--event", default="SessionStart",
                   choices=["SessionStart", "UserPromptSubmit"])
    p.add_argument("--budget", type=int, default=hook.DEFAULT_BUDGET,
                   help="注入预算（字符），默认 %d" % hook.DEFAULT_BUDGET)
    p.add_argument("-k", type=int, default=hook.DEFAULT_K)
    p.add_argument("--quiet", action="store_true",
                   help="失败静默退出（钩子模式默认 fail-open，绝不拦用户任务）")
    p.set_defaults(func=cmd_hook)

    p = sub.add_parser("preload", help="列出可预加载到目标设备的记忆")
    p.add_argument("target", help="目标设备名")
    p.add_argument("-k", type=int, default=heat.PRELOAD_BUDGET)
    p.add_argument("--cluster", action="store_true",
                   help="整簇预加载：取当前最热节点所在的记忆簇（v0.14）")
    p.set_defaults(func=cmd_preload)

    p = sub.add_parser("delta", help="生成本库 → 另一设备的 DSS 差异包")
    p.add_argument("remote_db", help="对端设备记忆库路径（本机模拟）")
    p.add_argument("--out", default=None, help="差异包输出文件（默认打印）")
    p.add_argument("--passphrase", default=None,
                   help="加密口令（手动搬运时用：拷到移动硬盘/U 盘/离线归档时加一把，"
                        "取回时传同一把。不给则由源码种子自动派生）")
    p.add_argument("--plaintext", action="store_true",
                   help="产出明文 JSON（不推荐：记忆内容将完全暴露）")
    p.set_defaults(func=cmd_delta)

    p = sub.add_parser("apply", help="把 DSS 差异包并入本库")
    p.add_argument("file", help="差异包 JSON 文件（密文信封或明文 JSON 都接受）")
    p.add_argument("--passphrase", default=None,
                   help="解密口令：与生成时的同一把；生成时未给口令则省略")
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("publish", help="把本设备未发布的记忆差分包写入同步文件夹（网盘中转）")
    p.add_argument("--dir", required=True, help="同步文件夹（百度网盘同步盘/坚果云/OneDrive/U盘/局域网共享）")
    p.add_argument("--passphrase", default=None, help="端到端加密口令（推荐，收发需一致）")
    p.add_argument("--plaintext", action="store_true", help="明文写入（不推荐，需显式确认）")
    p.add_argument(
        "--force",
        action="store_true",
        help="忽略本地「已发布」记录，重发全量。"
        "用于云盘侧差分包丢失后重建通道（否则记忆会被锁死、推不出去）",
    )
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("fetch", help="从同步文件夹取回并应用其他设备的差分包")
    p.add_argument("--dir", required=True)
    p.add_argument("--passphrase", default=None, help="端到端加密口令（与发布端一致）")
    p.set_defaults(func=cmd_fetch)

    p = sub.add_parser("sync",
                       help="一键双向同步：先取回其他设备记忆，再发布本机新记忆（v0.17）")
    p.add_argument("--dir", default=None,
                   help="同步文件夹（通道目录）；省略则用本机已配置的通道（v0.22）")
    p.add_argument("--passphrase", default=None,
                   help="端到端加密口令（省略则用随通道同步的通道密钥）")
    p.add_argument("--plaintext", action="store_true", help="明文写入（不推荐，需显式确认）")
    p.add_argument("--netdisk", action="store_true",
                   help="先跑网盘文件夹级双向再跑包级同步（需已 netdisk-connect 接线，v0.18）")
    p.set_defaults(func=cmd_sync)

    p = sub.add_parser("netdisk-status", help="网盘三端直达体检（rclone/授权/云盘目录/基线）")
    p.add_argument("--dir", default=None, help="同步文件夹（通道目录）")
    p.set_defaults(func=cmd_netdisk_status)

    p = sub.add_parser("netdisk-connect",
                       help="三步接线：rclone 就位 → 授权 → 首次拉取（无头端自动装 rclone）")
    p.add_argument("--dir", required=True, help="本机同步文件夹（通道目录）")
    p.add_argument("--provider", choices=["onedrive", "jianguoyun"], default="onedrive",
                   help="网盘（默认 onedrive；建议两家各接一次：坚果云主通道 + OneDrive 备胎，v0.19）")
    p.add_argument("--role", choices=["primary", "backup"], default=None,
                   help="主备角色（缺省按网盘默认：坚果云=primary 主通道，OneDrive=backup 备胎，v0.20）")
    p.add_argument("--remote", default="membridge",
                   help="网盘内相对路径（各端必须一致，默认 membridge）")
    p.add_argument("--paste-token", default=None,
                   help="OneDrive 授权 token JSON（在有浏览器的机器跑 `rclone authorize onedrive` 得到）")
    p.add_argument("--webdav-user", default=None, help="坚果云账号（配合 --provider jianguoyun）")
    p.add_argument("--webdav-pass", default=None,
                   help="坚果云应用密码（网页「安全选项 → 第三方应用管理」生成；只落盘不打印）")
    p.add_argument("--drive-dir", default=None, help="手动指定本机云盘目录（跳过自动探测）")
    p.set_defaults(func=cmd_netdisk_connect)

    p = sub.add_parser("netdisk-sync",
                       help="网盘文件夹级双向同步，随后链式跑包级 sync（三端自动双向的完整一轮）")
    p.add_argument("--dir", default=None,
                   help="同步文件夹（通道目录）；省略则用本机已配置的通道（v0.22）")
    p.add_argument("--passphrase", default=None, help="端到端加密口令（省略则用通道密钥）")
    p.add_argument("--plaintext", action="store_true", help="明文写入（不推荐，需显式确认）")
    p.set_defaults(func=cmd_netdisk_sync)

    p = sub.add_parser("netdisk-disconnect", help="撤销网盘接线：删除授权段与本机基线标记")
    p.add_argument("--dir", default=None, help="同步文件夹（清除其中的基线标记）")
    p.add_argument("--provider", choices=["onedrive", "jianguoyun"], default=None,
                   help="只撤销某一家（缺省两家全撤）")
    p.set_defaults(func=cmd_netdisk_disconnect)

    p = sub.add_parser("stats", help="记忆库统计")
    p.set_defaults(func=cmd_stats)

    p = sub.add_parser("channel",
                       help="通道一致性体检：本机与其他设备是否指向同一个云盘通道（v0.13）")
    p.add_argument("--move", default=None, metavar="新目录",
                   help="迁移通道宿主：把通道文件复制到新目录并改本机指向（v0.20）。"
                        "差分包 append-only + 内容指纹去重，迁移天然安全")
    p.set_defaults(func=cmd_channel)

    p = sub.add_parser(
        "schema",
        help="容器一致性体检：本端容器清单 / 指纹 / 与对端对账（v0.16）",
    )
    p.add_argument("--json", action="store_true",
                   help="以 JSON 输出本端容器清单（供另一端 --peer 对账）")
    p.add_argument("--peer", default=None, help="对账另一端导出的容器清单 JSON 文件")
    p.set_defaults(func=cmd_schema)

    p = sub.add_parser("export", help="导出人类可读的 Markdown 视图（只读，不回写）")
    p.add_argument("--out", default=None, help="输出 .md 文件路径（默认打印到屏幕）")
    p.add_argument("--force", action="store_true", help="目标已存在时允许覆盖")
    p.set_defaults(func=cmd_export)

    p = sub.add_parser("recall-hint",
                       help="打印常驻召回提示（粘贴进 CLAUDE.md / AGENTS.md，自愿启用）")
    p.set_defaults(func=cmd_recall_hint)

    p = sub.add_parser("handoff",
                       help="查看当前工作台：最新交接卡原文与生效状态（v0.15）")
    p.set_defaults(func=cmd_handoff)

    p = sub.add_parser("handoff-hint",
                       help="打印常驻交接提示（粘贴进 CLAUDE.md / AGENTS.md，自愿启用）")
    p.set_defaults(func=cmd_handoff_hint)

    p = sub.add_parser(
        "rebuild-edges",
        help="全量重建语义关联边（常规 add 已增量建边；调整 λ/阈值后或异常时使用）",
    )
    p.add_argument("--min-weight", type=float, default=0.15,
                   help="低于该权重的关联不落库（默认 0.15）")
    p.set_defaults(func=cmd_rebuild_edges)

    p = sub.add_parser("gateway",
                       help="手机/平板接入网关（基站模式：口令保护的 HTTP 接入，详见 docs/mobile.md）")
    p.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0，局域网可访问）")
    p.add_argument("--port", type=int, default=8766)
    p.add_argument("--token", default=None,
                   help="访问口令（默认：环境变量 MEMBRIDGE_TOKEN，其次库内托管口令）")
    p.add_argument("--allow", default=None,
                   help="可选 IP 白名单：逗号分隔的 IP 或前缀（如 192.168.1.,100.64.）；"
                        "不匹配的来源一律 403")
    p.add_argument("--cert", default=None, help="TLS 证书（跨网可达时启用，配合 --key）")
    p.add_argument("--key", default=None, help="TLS 私钥")
    p.set_defaults(func=cmd_gateway)

    p = sub.add_parser("gateway-token", help="显示网关访问口令（首次自动生成并托管）")
    p.set_defaults(func=cmd_gateway_token)

    p = sub.add_parser("mcp", help="启动 MCP server（供 Claude Code / Cursor 等接入）")
    p.add_argument("--http", action="store_true",
                   help="以远程 HTTP 模式运行（SSE/Streamable HTTP，供扣子 Coze 等平台经 URL 接入）")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--transport", default="streamable-http",
                   choices=["streamable-http", "sse"])
    p.set_defaults(func=cmd_mcp)

    p = sub.add_parser("init",
                       help="一键配置：云盘通道自动选定 + 一次性口令 + 平台接入 + 自动同步计划任务")
    p.add_argument("--all", action="store_true",
                   help="非交互：配置所有检测到的平台，并打印其余平台的手动指南")
    p.add_argument("--netdisk-dir", default=None,
                   help="直接指定云盘/同步文件夹路径（跳过询问）")
    p.add_argument("--skip-netdisk", action="store_true",
                   help="跳过云盘配置（仅单设备使用）")
    p.add_argument("--no-autosync", action="store_true",
                   help="不注册自动同步计划任务（默认注册，每 15 分钟自动同步）")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("autosync",
                       help="自动同步：重要记忆立即上云、普通记忆批量上云 + 取回其他设备记忆")
    p.add_argument("--passphrase", default=None,
                   help="口令（已托管到本机保险库时无需提供；供计划任务外的手动使用）")
    p.set_defaults(func=cmd_autosync)

    p = sub.add_parser("set-passphrase",
                       help="手动设置/修改自动同步口令（通常无需使用：init 会自动生成并托管）")
    p.add_argument("--clear", action="store_true",
                   help="清除本机托管的口令，改用随通道同步的通道密钥（各端一把钥匙）")
    p.set_defaults(func=cmd_set_passphrase)

    p = sub.add_parser("show-passphrase",
                       help="查看本机托管的同步口令（默认只显示指纹，--reveal 才显示原文）")
    p.add_argument("--reveal", action="store_true",
                   help="显示口令原文（v0.17 起默认掩码：口令一旦贴进聊天就等于泄露）")
    p.set_defaults(func=cmd_show_passphrase)

    p = sub.add_parser("doctor", help="环境自检：版本 / 记忆库 / 可选依赖 / 平台检测")
    p.set_defaults(func=cmd_doctor)

    from .lint import STALE_DAYS as _LINT_STALE_DAYS

    p = sub.add_parser("lint", help="记忆库内容体检：悬空边 / 孤立 / 陈旧 / 凭证泄露（只报告）")
    p.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    p.add_argument("--stale-days", type=int, default=_LINT_STALE_DAYS,
                   help=f"陈旧阈值（天，默认 {_LINT_STALE_DAYS}）：孤立且超期未访问才提示")
    p.add_argument("--fix-structure", action="store_true",
                   help="只删悬空边（结构修复，不碰记忆内容）")
    p.set_defaults(func=cmd_lint)

    p = sub.add_parser("import-md",
                       help="确定性导入：把 Markdown/文本日志条目批量写进记忆库（零 LLM）")
    p.add_argument("paths", nargs="+",
                   help="文件或目录（目录取 *.md 与 *.txt，按文件名排序）")
    p.add_argument("--dry-run", action="store_true", help="只解析与判重，不写入")
    p.add_argument("--tags", default="imported", help="附加标签（默认 imported）")
    p.add_argument("--scene", default=None, help="场景域（默认自动分类）")
    p.add_argument("--migration", default=None,
                   help="迁移标签 local/edge/cloud（默认自动判定，隐私词照走 local）")
    p.add_argument("--kind", default="", choices=["", "fact", "procedure", "handover"],
                   help="可选标注（默认空 = 不标注）")
    p.add_argument("--min-len", type=int, default=8,
                   help="条目最短字符数，过滤碎屑行（默认 8）")
    p.set_defaults(func=cmd_import_md)

    p = sub.add_parser("session-ingest",
                       help="会话索引沉淀：只读扫描会话归档，每个任务写一条索引（零 LLM）")
    p.add_argument("projects_dir", nargs="?", default=None,
                   help="会话归档根目录（默认 ~/.workbuddy/projects）")
    p.add_argument("--dry-run", action="store_true", help="只扫描与判重，不写库")
    p.add_argument("--since", default="", help="只索引该日期起的会话（YYYY-MM-DD）")
    p.add_argument("--limit", type=int, default=300,
                   help="最多索引多少个会话（默认 300）")
    p.add_argument("--max-files", type=int, default=6,
                   help="每条索引最多列几个产出文件名（默认 6）")
    p.add_argument("--tags", default="session,index", help="附加标签")
    p.add_argument("--scene", default=None, help="场景域（默认自动分类）")
    p.add_argument("--migration", default=None,
                   help="迁移标签 local/edge/cloud（默认自动判定，隐私词照走 local）")
    p.add_argument("--kind", default="", choices=["", "fact", "procedure", "handover"],
                   help="可选标注（默认空 = 不标注）")
    p.add_argument("--verbose", action="store_true", help="逐条打印索引")
    p.set_defaults(func=cmd_session_ingest)

    p = sub.add_parser("slots",
                       help="硬档案槽位表：show / set / check（v0.34，跨场景固定关键字段登记）")
    p.add_argument("action", nargs="?", default="show",
                   choices=["show", "set", "check"], help="动作（默认 show）")
    p.add_argument("key", nargs="?", help="slots set 的槽位键名")
    p.add_argument("value", nargs="?", help="slots set 的槽位值")
    p.add_argument("--scene", default="",
                   help="场景过滤/归属：identity/job/work/life/finance/custom")
    p.add_argument("--dry-run", action="store_true", help="只打印拟写入内容")
    p.set_defaults(func=cmd_slots)

    p = sub.add_parser("ledger",
                       help="结构化事件流水：list / add / import（v0.34，跨场景 append-only）")
    p.add_argument("action", nargs="?", default="list",
                   choices=["list", "add", "import"], help="动作（默认 list）")
    p.add_argument("path", nargs="?", help="ledger import 的 CSV 路径")
    for opt, field in (("--date", "日期"), ("--subject", "主体"),
                       ("--item", "事项"), ("--channel", "渠道"),
                       ("--email", "账号邮箱"), ("--version", "版本附件"),
                       ("--status", "状态"), ("--receipt", "回执")):
        p.add_argument(opt, dest=field, default="",
                       help=("按%s过滤" if opt in ("--subject", "--status") else "%s") % field)
    p.add_argument("--scene", default="", help="按场景过滤（job/work/life/finance/...）")
    p.add_argument("--limit", type=int, default=50, help="list 最多显示条数")
    p.set_defaults(func=cmd_ledger)

    args = parser.parse_args(argv)
    return args.func(args)
