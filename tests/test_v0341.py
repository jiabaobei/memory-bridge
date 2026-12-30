"""v0.34.1 回归测试：会话索引 sid 判重、24h 兜底不被重要包/空转重置、Delta 字段完整传递。

全部使用临时目录 + HashingEmbedder（零网络、秒级完成），断言真实库内结果与
接收端真实入库结果，绝不靠硬编码预期字符串充数。
"""

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from membridge import capabilities, channel as _ch, dss, session_ingest, sync_agent, vault  # noqa: E402
from membridge.cli import cmd_session_ingest  # noqa: E402
from membridge.embeddings import HashingEmbedder  # noqa: E402
from membridge.node import MemoryNode  # noqa: E402
from membridge.store import MemoryStore  # noqa: E402
from membridge.transport import PassphraseCryptor  # noqa: E402

_EMB = HashingEmbedder()


class _Env:
    """统一隔离 best_embedder、项目目录与口令环境变量，跑完必还原。"""

    def __init__(self):
        # 与 test_sync_agent 一致：系统临时目录不手动强删（规避 Windows SQLite 句柄延迟释放 WinError 32）
        self.root = tempfile.mkdtemp(prefix="mb-v0341-")
        self.projects = Path(self.root) / "projects"
        self.projects.mkdir()

    def __enter__(self):
        self._orig_best = capabilities.best_embedder
        self._orig_pdir = session_ingest.default_projects_dir
        self._orig_env = os.environ.pop("MEMBRIDGE_PASSPHRASE", None)
        capabilities.best_embedder = lambda: _EMB
        session_ingest.default_projects_dir = lambda: self.projects
        return self

    def __exit__(self, *exc):
        import gc
        gc.collect()
        capabilities.best_embedder = self._orig_best
        session_ingest.default_projects_dir = self._orig_pdir
        if self._orig_env is not None:
            os.environ["MEMBRIDGE_PASSPHRASE"] = self._orig_env

    def write_session(self, sid, title, artifacts):
        d = self.projects / f"s-{sid}"
        d.mkdir(parents=True, exist_ok=True)
        lines = [{"type": "ai-title", "aiTitle": title},
                 {"type": "message", "role": "assistant",
                  "content": [{"type": "text", "text": "产出 " + " 和 ".join(artifacts)}]}]
        p = d / f"{sid}-3456-7890.jsonl"
        p.write_text("\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n",
                     encoding="utf-8")
        return p


def _store(tmp_root, name="本机", device="本机"):
    db = str(Path(tmp_root) / f"{name}.db")
    store = MemoryStore(db, device=device)
    ch = tempfile.mkdtemp(dir=tmp_root)
    store.set_netdisk(ch)
    vault.save_passphrase(store, "测试口令")
    return store, ch


def _add(store, text, confidence=0.5):
    node = MemoryNode(content=text, embedding=_EMB.embed(text), confidence=confidence,
                      migration="edge", device=store.device_name)
    store.add(node)
    return node


def _open_packages(ch):
    pkgs = []
    for fn in sorted(os.listdir(os.path.join(ch, "outbox"))):
        raw = Path(ch, "outbox", fn).read_bytes().decode("utf-8")
        env = json.loads(raw)
        cryptor = PassphraseCryptor(_ch.derive_key(), salt=bytes.fromhex(env["salt"]))
        pkgs.append(dss.Delta.from_json(cryptor.decrypt(env["token"])))
    return pkgs


def _cli_args(db, root):
    return argparse.Namespace(projects_dir=str(root), dry_run=False, since="", limit=50,
                              max_files=6, tags="session,index", scene=None, migration=None,
                              kind="", verbose=False, db=db, device="测试机")


# 1. 保留文件名可检索 + 按 sid 判重（autosync 与 CLI 一致）
def test_index_line_keeps_artifacts():
    e = {"date": "2026-12-30", "title": "岗位筛选", "artifacts": ["岗位表.xlsx"], "sid": "abcd1234"}
    line = session_ingest.index_line(e)
    assert "岗位表.xlsx" in line and "abcd1234" in line, line


def test_autosync_ingest_dedup_by_sid_and_content_frozen():
    with _Env() as env:
        store, _ch_dir = _store(env.root)
        env.write_session("1111aaaa", "制作岗位表", ["岗位表v1.xlsx"])
        sync_agent.ingest_new_sessions(store, out=lambda _: None)
        assert store.count_nodes() == 1
        first_content = store.all_nodes()[0].content
        assert "岗位表v1.xlsx" in first_content

        # 同一会话推进，产出文件列表变化（正是旧版判重失效的根因）
        env.write_session("1111aaaa", "制作岗位表", ["岗位表v1.xlsx", "投递记录.csv", "说明.md"])
        sync_agent.ingest_new_sessions(store, out=lambda _: None)
        sync_agent.ingest_new_sessions(store, out=lambda _: None)
        assert store.count_nodes() == 1, "同一 sid 产出列表变化后不得新增索引"
        assert store.all_nodes()[0].content == first_content, "内容冻结：不得改写已有索引文本"
        store.close()


def test_cli_ingest_dedup_by_sid_matches_autosync():
    with _Env() as env:
        db = str(Path(env.root) / "cli.db")
        env.write_session("2222bbbb", "做周报", ["周报A.docx"])
        cmd_session_ingest(_cli_args(db, env.projects))
        env.write_session("2222bbbb", "做周报", ["周报B.docx", "附件.pdf"])
        cmd_session_ingest(_cli_args(db, env.projects))
        store = MemoryStore(db)
        rows = list(store.conn.execute("SELECT content FROM nodes"))
        assert len(rows) == 1 and "周报A.docx" in rows[0][0], rows
        store.close()


# 2. 24h 兜底：只在真正发布普通包时刷新 last_publish_at；不被重要包/空转重置、不被挤死
def test_last_publish_only_updated_when_routine_sent():
    with _Env() as env:
        store, ch = _store(env.root)
        t_old = time.time() - 25 * 3600
        # 空转一轮：未发包，时间戳不动
        store._set_meta("last_publish_at", str(t_old))
        sync_agent.run_autosync(store_path=store.path, out=lambda _: None)
        assert abs(float(store._get_meta("last_publish_at")) - t_old) < 1.0

        # 只发重要包、普通记忆未达批量条件（<5 条且 <24h）：普通计时不被重要包重置
        t_2h = time.time() - 2 * 3600
        store._set_meta("last_publish_at", str(t_2h))
        _add(store, "一条重要记忆", confidence=0.95)
        _add(store, "一条普通记忆", confidence=0.5)
        sync_agent.run_autosync(store_path=store.path, out=lambda _: None)
        assert abs(float(store._get_meta("last_publish_at")) - t_2h) < 1.0, \
            "仅发重要包不得刷新普通记忆的 24h 计时"
        store.close()


def test_routine_24h_fallback_and_not_starved_by_important():
    with _Env() as env:
        store, ch = _store(env.root)
        # 3 条普通（<5 批量线），但距上次发布 25h → 24h 兜底必须触发
        for i in range(3):
            _add(store, f"普通兜底记忆{i}", confidence=0.5)
        store._set_meta("last_publish_at", str(time.time() - 25 * 3600))
        sync_agent.run_autosync(store_path=store.path, out=lambda _: None)
        pkgs = _open_packages(ch)
        texts = {n["content"] for p in pkgs for n in p.nodes}
        assert {f"普通兜底记忆{i}" for i in range(3)} <= texts, f"24h 兜底未触发: {texts}"
        assert abs(float(store._get_meta("last_publish_at")) - time.time()) < 60.0
        store.close()

    with _Env() as env:
        # 同轮既有重要记忆又有 ≥5 条普通记忆：两者都要发出（不被 elif 挤死）
        store, ch = _store(env.root)
        _add(store, "重要记忆X", confidence=0.95)
        for i in range(5):
            _add(store, f"普通批量{i}", confidence=0.5)
        store._set_meta("last_publish_at", str(time.time()))
        sync_agent.run_autosync(store_path=store.path, out=lambda _: None)
        pkgs = _open_packages(ch)
        texts = {n["content"] for p in pkgs for n in p.nodes}
        expected = {"重要记忆X"} | {f"普通批量{i}" for i in range(5)}
        assert expected <= texts, f"同轮有重要记忆时普通记忆被挤掉: {texts}"
        store.close()


# 3. 重要记忆包字段完整（seq/schema/schema_fp/edges_v2）+ 接收端实收不丢节点
def test_important_package_fields_and_receiver_apply():
    with _Env() as env:
        store, ch = _store(env.root, name="sender", device="发送端")
        _add(store, "重要密码箱位置", confidence=0.95)
        store._set_meta("last_publish_at", str(time.time()))
        sync_agent.run_autosync(store_path=store.path, out=lambda _: None)
        pkgs = _open_packages(ch)
        assert len(pkgs) == 1
        pkg = pkgs[0]
        assert pkg.seq and pkg.seq > 0, f"重要包 seq 应 >0: {pkg.seq}"
        assert pkg.schema and pkg.schema_fp, "重要包缺 schema / schema_fp"
        assert isinstance(pkg.edges_v2, list)
        store.close()

        # 接收端实收：节点入库、水位线推进；后续普通包应用时节点不丢
        rx = MemoryStore(str(Path(env.root) / "rx.db"), device="接收端")
        r1 = dss.apply_delta(rx, pkg)
        assert r1["nodes_added"] == 1, r1
        wm_key = f"sync_watermark_{pkg.from_device}"
        assert int(rx._get_meta(wm_key) or 0) == pkg.seq, "接收端水位线未更新"
        rx.close()
