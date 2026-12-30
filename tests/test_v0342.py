"""v0.34.2：跨设备同步包（apply_delta）会话索引按 sid 判重测试（零网络）。"""
import tempfile

from membridge import session_ingest
from membridge.dss import Delta, apply_delta
from membridge.node import MemoryNode
from membridge.store import MemoryStore


def _mk_store() -> MemoryStore:
    path = tempfile.mkdtemp() + "/mb.db"
    return MemoryStore(path, device="local-test")


def _idx_node(content: str, sid: str = "") -> dict:
    n = MemoryNode(content=content, embedding=[0.1, 0.2],
                   tags=["session", "autosync"])
    return n.to_dict()


def test_session_sid_of_distinguishes_index_from_normal():
    s = session_ingest.session_sid_of("[2026-12-30] 任务:测 | 产出:a.md | 会话:abcd1234")
    assert s == "abcd1234", s
    assert session_ingest.session_sid_of("普通记忆正文") is None
    assert session_ingest.session_sid_of("正文提到 | 会话:abcd1234 但不在行尾。") is None
    assert session_ingest.session_sid_of("") is None


def test_has_sid_exact_suffix_no_prefix_collision():
    st = _mk_store()
    st.add(MemoryNode(content="[2026-12-30] 任务:x | 会话:abc2",
                      tags=["session"]))
    assert session_ingest.has_sid(st, "abc2") is True
    assert session_ingest.has_sid(st, "abc") is False
    assert session_ingest.has_sid(st, "") is False


def test_apply_delta_skips_existing_sid_index_but_keeps_other_memories():
    st = _mk_store()
    st.add(MemoryNode(
        content=session_ingest.index_line({
            "date": "2026-12-29", "title": "旧窗口", "artifacts": ["a.md"],
            "sid": "abcd1234"}),
        tags=["session"]))
    incoming = [
        session_ingest.index_line({
            "date": "2026-12-29", "title": "新窗口", "artifacts": ["b.md"],
            "sid": "abcd1234"}),
        "这是一条正常的非索引业务记忆，必须照常入库",
    ]
    delta = Delta(from_device="peer", to_device="local-test",
                  nodes=[_idx_node(c) for c in incoming])
    res = apply_delta(st, delta)
    assert res["nodes_added"] == 1, res
    assert res["nodes_skipped"] == 1, res
    cnt = st.conn.execute(
        "SELECT COUNT(*) FROM nodes WHERE substr(content, -13) = '| 会话:abcd1234'"
    ).fetchone()[0]
    # 直接用精确长度核对
    cnt_exact = st.conn.execute(
        "SELECT COUNT(*) FROM nodes WHERE substr(content, ?) = ?",
        (-len("| 会话:abcd1234"), "| 会话:abcd1234"),
    ).fetchone()[0]
    assert cnt_exact == 1, cnt_exact
    assert st.conn.execute(
        "SELECT COUNT(*) FROM nodes WHERE content LIKE '这是一条正常的非索引业务记忆%'"
    ).fetchone()[0] == 1


def test_apply_delta_dedups_same_sid_within_single_package():
    st = _mk_store()
    lines = [
        session_ingest.index_line({
            "date": "2026-12-30", "title": f"窗口{i}", "artifacts": [f"f{i}.pdf"],
            "sid": "11112222"})
        for i in range(3)
    ]
    lines.append(session_ingest.index_line({
        "date": "2026-12-30", "title": "另一个会话", "artifacts": ["z.xlsx"],
        "sid": "33334444"}))
    delta = Delta(from_device="peer", to_device="local-test",
                  nodes=[_idx_node(c) for c in lines])
    res = apply_delta(st, delta)
    assert res["nodes_added"] == 2 and res["nodes_skipped"] == 2, res
    assert session_ingest.has_sid(st, "11112222") is True
    assert session_ingest.has_sid(st, "33334444") is True
    assert st.count_nodes() == 2


def test_apply_delta_survives_replay_of_consolidated_local_index():
    """模拟本库已合并为 1 条完整索引后，对端旧存档包重放旧碎片索引：不再回灌。"""
    st = _mk_store()
    merged = "[2026-12-28] 任务:更新记忆桥 | 产出:a.md,b.pdf,c.docx | 会话:7171b3a6"
    st.add(MemoryNode(content=merged, tags=["session", "autosync"]))
    old_fragments = [
        "[2026-12-28] 任务:更新记忆桥 | 产出:a.md,b.md | 会话:7171b3a6",
        "[2026-12-28] 任务:更新记忆桥 | 产出:d.pdf,e.xlsx | 会话:7171b3a6",
    ]
    delta = Delta(from_device="我的电脑", to_device="local-test",
                  nodes=[_idx_node(c) for c in old_fragments])
    res = apply_delta(st, delta)
    assert res["nodes_added"] == 0 and res["nodes_skipped"] == 2, res
    assert st.count_nodes() == 1
    assert st.get(st.all_nodes()[0].node_id).content == merged
