"""v0.34 回归测试：跨场景硬档案槽位表 + 结构化事件流水。

零依赖风格（不依赖 pytest），与 test_v033.py 同用 tempfile + argparse.Namespace
直调命令函数；重点锁死「场景无关判据、按表登记、内容冻结、逐条判重、PAMS 一致」。
"""

import argparse
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))

from membridge import registration  # noqa: E402
from membridge.cli import cmd_ledger, cmd_slots  # noqa: E402
from membridge.privacy import default_migration  # noqa: E402
from membridge.store import MemoryStore  # noqa: E402


def _args(db, **kw):
    d = dict(db=str(db), device="测试机", action="show", key=None, value=None,
             path=None, scene="", dry_run=False, limit=50)
    for field in registration.LEDGER_FIELDS:
        d[field] = ""
    d.update(kw)
    return argparse.Namespace(**d)


def _count(store, prefix):
    return store.conn.execute(
        "SELECT count(*) FROM nodes WHERE content LIKE ?", (prefix + "%",)
    ).fetchone()[0]


def test_slot_criteria_cover_all_scenes():
    scenes = {v[0] for v in registration.DEFAULT_SLOTS.values()}
    assert {"identity", "job", "work", "life", "finance"}.issubset(scenes)
    assert "identity" in registration.SCENES and "custom" in registration.SCENES


def test_slot_set_show_check_and_dedup():
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "memory.db"
        cmd_slots(_args(db, action="check"))
        cmd_slots(_args(db, action="set", key="name", value="鲜妤佳"))
        cmd_slots(_args(db, action="set", key="apply_email", value="1464183863@qq.com"))
        cmd_slots(_args(db, action="set", key="data_path", value="D:/membridge/memory.db"))
        cmd_slots(_args(db, action="set", key="subscription", value="坚果云会员"))
        cmd_slots(_args(db, action="set", key="name", value="鲜妤佳"))  # 同值判重
        store = MemoryStore(str(db), device="测试机")
        assert _count(store, registration.SLOT_PREFIX) == 4
        cur = registration.current_slots(store)
        assert cur["name"] == "鲜妤佳"
        assert cur["apply_email"] == "1464183863@qq.com"
        assert registration.slot_scenes(store)["data_path"] == "work"
        assert registration.slot_scenes(store)["subscription"] == "life"
        # 内容冻结：改值只追加新节点，旧节点一字不改
        cmd_slots(_args(db, action="set", key="name", value="新姓名"))
        assert _count(store, registration.SLOT_PREFIX) == 5
        assert registration.current_slots(store)["name"] == "新姓名"
        assert store.conn.execute(
            "SELECT 1 FROM nodes WHERE content = ?",
            (registration.slot_line("name", "鲜妤佳"),),
        ).fetchone() is not None
        store.close()


def test_slot_custom_scene():
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "memory.db"
        cmd_slots(_args(db, action="set", key="channel_key", value="mb-639d44f1",
                        scene="work"))
        store = MemoryStore(str(db), device="测试机")
        cur = registration.current_slots(store)
        scenes = registration.slot_scenes(store)
        store.close()
        assert cur["channel_key"] == "mb-639d44f1"
        assert scenes["channel_key"] == "work"


def test_ledger_generic_add_list_and_dedup():
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "memory.db"
        kw = {"日期": "2026-12-27", "主体": "TÜV SÜD",
              "事项": "Representative, Sales", "渠道": "Boss直聘",
              "账号邮箱": "1464183863@qq.com", "版本附件": "v12b",
              "状态": "已投递", "回执": "确认邮件", "scene": "job"}
        cmd_ledger(_args(db, action="add", **kw))
        cmd_ledger(_args(db, action="add", **kw))  # 判重
        cmd_ledger(_args(db, action="add", **{
            "日期": "2026-12-27", "主体": "国网电费",
            "事项": "12月缴费", "状态": "已缴", "scene": "life"}))
        store = MemoryStore(str(db), device="测试机")
        assert _count(store, registration.LEDGER_PREFIX) == 2
        rows = registration.ledger_rows(store)
        assert rows[0]["主体"] == "国网电费" and rows[0]["场景"] == "life"
        cmd_ledger(_args(db, action="list", scene="job"))
        cmd_ledger(_args(db, action="list", 主体="TÜV"))
        store.close()


def test_ledger_import_csv():
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "memory.db"
        csv_path = Path(td) / "batch.csv"
        csv_path.write_text(
            "日期,场景,公司,职位,平台,邮箱,附件版本,状态,备注\n"
            "2026-12-27,job,A公司,开发岗,Boss直聘,1464183863@qq.com,v12b,已投,回执1\n"
            "2026-12-27,work,B单位,月报提交,云盘,15282565895@163.com,v2,已交,回执2\n"
            "2026-12-27,job,A公司,开发岗,Boss直聘,1464183863@qq.com,v12b,已投,回执1\n",
            encoding="utf-8-sig",
        )
        cmd_ledger(_args(db, action="import", path=str(csv_path)))
        store = MemoryStore(str(db), device="测试机")
        assert _count(store, registration.LEDGER_PREFIX) == 2
        rows = registration.ledger_rows(store)
        assert {r["主体"] for r in rows} == {"A公司", "B单位"}
        assert all(r["事项"] and r["渠道"] for r in rows)
        store.close()


def test_registration_pams_and_tags():
    with tempfile.TemporaryDirectory() as td:
        db = Path(td) / "memory.db"
        cmd_slots(_args(db, action="set", key="name", value="测试"))
        cmd_ledger(_args(db, action="add", **{"日期": "2026-12-27", "主体": "C单位"}))
        store = MemoryStore(str(db), device="测试机")
        rows = store.conn.execute(
            "SELECT content, tags, migration, kind FROM nodes"
        ).fetchall()
        assert len(rows) == 2
        for content, tags, migration, kind in rows:
            assert kind == "fact"
            assert migration == default_migration(content)
            assert ("slot" in tags) or ("ledger" in tags)
        store.close()
