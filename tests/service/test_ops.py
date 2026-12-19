"""状态机的场景测试。

不依赖 pytest：函数名以 test_ 开头即可被 tests/run_tests.py 收集。
每个用例都用**临时数据库**，不碰真实的运维状态。
"""

from __future__ import annotations

import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

import pandas as pd

from service.ops.store import OpsStore
from service.ops.context import ServiceBag
from service.ops.manager import Manager
from service.ops.messages import MessageLevel, StateStatus
from service.ops.states import STATES


# ---------------------------------------------------------------- 替身
class FakeDS:
    """假的数据端口：只回答状态机关心的几个问题。"""

    def __init__(self, overdue_days: int = 1):
        self.overdue_days = overdue_days
        self.force_overdue = True      # 与旧口径一致：这两张手工表默认已逾期
        self.auto_alarms: tuple[str, ...] = ()

    def data_health(self, today=None):
        """新鲜度判定归数据层：这里只**模拟它的结论**（service 不再自己算）。"""
        if not self.force_overdue:
            return []
        rows = []
        for name in ("cb_holdings", "insider_net", *self.auto_alarms):
            rows.append({
                "table": name, "freq": "Q", "lag_days": 45, "kind": "single",
                "expect": "2026-09-30", "actual": "2026-06-30",
                "empty": False, "missing_meta": False, "stale": True,
                "overdue": True, "days_behind": self.overdue_days,
                "category": "auto" if name in self.auto_alarms else "manual",
                "level": "alarm",
                "text": f"{name} 已 {self.overdue_days} 天未更新（期望 ≤{self.overdue_days} 天）",
            })
        return rows

    def run_update(self, **kwargs):
        class R:
            success = True
            window_complete = True
            failed = 0
            details = []

            def summary(self):
                return "假更新"
        return R()

    def metadata(self):
        return pd.DataFrame([
            {"name": "cb_holdings", "freq": "Q", "end_date": "2026-06-30"},
            {"name": "insider_net", "freq": "M", "end_date": "2026-09-30"},
        ])

    def covered_tables(self):
        return {"cb_holdings", "insider_net"}

    def read(self, name, **_):
        import numpy as np

        idx = pd.bdate_range("2026-10-01", "2026-11-04")
        return pd.Series(np.linspace(100, 110, len(idx)), index=idx, name=name)

    def series_map(self, tables):
        idx = pd.bdate_range("2026-01-01", periods=5)
        return {f"{t}:close": pd.Series(1.0, index=idx) for t in tables}

    def check(self):
        return pd.DataFrame()


class FakeCards:
    def __init__(self, fail: set[str] | None = None):
        self.fail = fail or set()

    def required_tables(self, asset):
        return ("csi_all",)


    def panel_kind(self, asset):
        return None          # 假端口：不真取面板

    def last_data_date(self, asset, panel):
        return "2026-11-02"

    def exists(self, asset, date):
        return False

    def generate(self, asset, panel, meta=None, date=None, state=None, freshness=None):
        if asset in self.fail:
            raise RuntimeError("假失败")
        return Path(f"/tmp/{asset}_{date}.md")

    def generate_macro(self, asset, month, panel, meta=None, state=None, freshness=None):
        if asset in self.fail:
            raise RuntimeError("假失败")
        return Path(f"/tmp/{asset}_{month}.md")

    def macro_month(self, freshness=None):
        return "2026-11"

    def exists(self, asset, date, kind="card"):
        return False


class FakeState:
    """假的状态端口：只返回一份标签。"""

    def required_tables(self, asset):
        return ("csi_all",)

    def state_view(self, asset, panel):
        import pandas as pd

        return {"labels": pd.Series(dtype=str), "label_name": {},
                "labels_order": (), "version": "fake", "line": "假状态"}

    def profile(self, asset, panel):
        """假端口也要实现真端口的方法——**桩缺方法本身就是桩的 bug**。

        2026-11-22：服务层在装配点把画像塞进 `state["profile"]`（causual 核心不 import 状态层），
        这个桩没跟上，4 条 service 测试直接红。
        """
        import pandas as pd

        return pd.DataFrame(columns=["label", "share", "n"])


def _tmp():
    d = tempfile.mkdtemp()
    return Path(d) / "ops.sqlite"


def _mgr(path, cards=None, ds=None):
    bag = ServiceBag({"datahub": ds or FakeDS(),
                      "causual": cards or FakeCards(),
                      "state": FakeState()})
    return Manager(STATES, bag, path)


def _overdue(m, days=1):
    """让替身数据端口报"手工表逾期"（判定本身在数据层，service 只管报不报）。"""
    ds = m.services["datahub"]
    ds.force_overdue = True
    ds.overdue_days = days


# ---------------------------------------------------------------- 用例
def test_crash_recovery_goes_blocked():
    """running → blocked + UNEXPECTED_INTERRUPT，不自动重跑。"""
    p = _tmp()
    m = _mgr(p)
    m.store.set_status("fetch", StateStatus.RUNNING.value, touch=True)

    m2 = _mgr(p)
    m2.recover()          # 恢复现在只发生在启动/run 开始时
    st = m2.status()["fetch"]
    assert st["state"] == "blocked", st
    assert st["blocking_msg_id"], "blocked 必须能定位到消息"

    msgs = m2.store.messages(unacked_only=True)
    assert any(x["level"] == "error" for x in msgs)


def test_error_cannot_be_skipped():
    p = _tmp()
    m = _mgr(p)
    m.store.save_result("fetch", StateStatus.BLOCKED.value,
                        messages=[{"id": "m-e1", "level": "error", "text": "坏了",
                                   "state": "fetch", "created_at": "2026-01-01"}],
                        blocking_msg_id="m-e1")
    r = m.ack("m-e1", "skip")
    assert not r["ok"] and r["allowed"] == ["retry"]


def test_error_retry_resets_state():
    p = _tmp()
    m = _mgr(p)
    m.store.save_result("fetch", StateStatus.BLOCKED.value,
                        messages=[{"id": "m-e2", "level": "error", "text": "坏了",
                                   "state": "fetch", "created_at": "2026-01-01"}],
                        blocking_msg_id="m-e2")
    r = m.ack("m-e2", "retry")
    assert r["ok"] and r["result"] == "rerun"
    assert m.status()["fetch"]["state"] == "pending"


def test_info_only_allows_ack():
    p = _tmp()
    m = _mgr(p)
    m.store.save_result("validate", StateStatus.DONE.value,
                        messages=[{"id": "m-i1", "level": "info", "text": "通知",
                                   "state": "validate", "created_at": "2026-01-01"}])
    assert not m.ack("m-i1", "retry")["ok"]
    assert not m.ack("m-i1", "skip")["ok"]
    r = m.ack("m-i1", "ack")
    assert r["ok"] and r["result"] == "ack_only"
    assert m.status()["validate"]["state"] == "done", "INFO 的确认不应改状态"


def test_skip_once_keeps_checking():
    """skip(once) 记 SNOOZED：下次仍会重新检查。"""
    p = _tmp()
    m = _mgr(p)
    m.store.save_result("validate", StateStatus.WAITING_ACK.value,
                        messages=[{"id": "m-w1", "level": "warning", "text": "逾期",
                                   "state": "validate", "key": "cb_holdings",
                                   "period": "2026-06-30", "created_at": "2026-01-01"}],
                        blocking_msg_id="m-w1")
    r = m.ack("m-w1", "skip", remind_at="once")
    assert r["result"] == "skip"
    assert m.status()["validate"]["state"] == "snoozed"
    assert not m.store.snoozes("validate"), "once 不应留下静音记录"


def test_snooze_is_per_message():
    """静音一张表，不该把整个状态也静音。"""
    p = _tmp()
    m = _mgr(p)
    _overdue(m)
    m.store.set_status("fetch", StateStatus.DONE.value)
    m._refresh()

    r = m.run()
    assert r["validate"]["status"] == "waiting_ack"
    warns = [x for x in m.store.messages(unacked_only=True) if x["level"] == "warning"]
    assert len(warns) == 2, [w["key"] for w in warns]

    # 静音其中一张
    m.ack(warns[0]["id"], "skip", remind_at="period_change")
    m2 = _mgr(p)
    m2.store.set_status("fetch", StateStatus.DONE.value)
    m2._refresh()
    r2 = m2.run()
    assert r2["validate"]["status"] == "waiting_ack", "另一张仍应打断"

    # 把剩下的告警全部静音 → snoozed
    for x in [y for y in m2.store.messages(unacked_only=True)
              if y["level"] == "warning"]:
        m2.ack(x["id"], "skip", remind_at="period_change")
    m3 = _mgr(p)
    m3.store.set_status("fetch", StateStatus.DONE.value)
    m3._refresh()
    assert m3.run()["validate"]["status"] == "snoozed"


def test_snooze_expires_by_days():
    p = _tmp()
    m = _mgr(p)
    m.store.save_result("validate", StateStatus.WAITING_ACK.value,
                        messages=[{"id": "m-w2", "level": "warning", "text": "逾期",
                                   "state": "validate", "key": "cb_holdings",
                                   "period": "2026-06-30", "created_at": "2026-01-01"}],
                        blocking_msg_id="m-w2")
    m.ack("m-w2", "skip", remind_at="days:3")
    assert m.store.snoozes("validate")

    con = sqlite3.connect(str(p))
    con.execute("UPDATE ops_snooze SET remind_at='2000-01-01T00:00:00'")
    con.commit()
    con.close()

    m2 = _mgr(p)
    m2.store.set_status("fetch", StateStatus.DONE.value)
    m2._refresh()
    assert m2.run()["validate"]["status"] in ("waiting_ack", "blocked")


def test_repeated_run_does_not_bump_attempts():
    """日常重复运行不该让 attempts 一直涨。"""
    p = _tmp()
    m = _mgr(p)
    m.store.set_status("fetch", StateStatus.DONE.value)
    m._refresh()
    m.run()
    m._refresh()                      # status() 读的是内存快照，跑完要刷新
    first = int(m.status()["validate"]["attempts"])
    m.run()
    m._refresh()
    assert int(m.status()["validate"]["attempts"]) == first, m.status()["validate"]


def test_run_log_written():
    p = _tmp()
    m = _mgr(p)
    m.store.set_status("fetch", StateStatus.DONE.value)
    m._refresh()
    r = m.run()
    last = m.store.last_run()
    assert last and last["run_id"] == r["run_id"]
    assert last["finished_at"]


def test_generate_cards_warns_on_partial_failure():
    p = _tmp()
    m = _mgr(p, cards=FakeCards(fail={"gold"}))
    for s in ("fetch", "validate"):
        m.store.set_status(s, StateStatus.DONE.value)
    m._refresh()
    r = m.run(only=["generate_cards"])
    assert r["generate_cards"]["status"] == "waiting_ack", r
    msgs = [x for x in m.store.messages(unacked_only=True) if x["level"] == "warning"]
    assert any(x["key"] == "gold" for x in msgs)


def test_generate_cards_errors_when_all_fail():
    p = _tmp()
    m = _mgr(p, cards=FakeCards(fail={"ashare", "gold"}))
    for s in ("fetch", "validate"):
        m.store.set_status(s, StateStatus.DONE.value)
    m._refresh()
    r = m.run(only=["generate_cards"])
    assert r["generate_cards"]["status"] == "blocked", r


def test_ack_unknown_message():
    p = _tmp()
    m = _mgr(p)
    assert not m.ack("不存在", "retry")["ok"]


def test_reset_forces_pending():
    p = _tmp()
    m = _mgr(p)
    m.store.set_status("fetch", StateStatus.DONE.value)
    m._refresh()
    assert m.reset("fetch")["ok"]
    assert m.status()["fetch"]["state"] == "pending"
    assert not m.reset("不存在")["ok"]


def test_reset_all_refuses_when_blocked():
    """有 blocked/waiting_ack 时不允许整轮重跑（会绕过确认）。"""
    p = _tmp()
    m = _mgr(p)
    m.store.set_status("fetch", StateStatus.DONE.value)
    m.store.set_status("validate", StateStatus.WAITING_ACK.value)
    m._refresh()
    r = m.reset_all()
    assert not r["ok"] and "validate" in r["reason"]


def test_reset_all_resets_settled_states():
    """done/snoozed 全部回 pending，attempts 清零但保留 last_attempts。"""
    p = _tmp()
    m = _mgr(p)
    for name in [x.name for x in STATES]:
        m.store.set_status(name, StateStatus.DONE.value, attempts=3)
    m.store.set_status("validate", StateStatus.SNOOZED.value, attempts=5)
    m._refresh()

    assert m.all_settled(), m.status()
    r = m.reset_all()
    assert r["ok"], r
    for name in [x.name for x in STATES]:
        st = m.status()[name]
        assert st["state"] == "pending", (name, st)
        assert int(st["attempts"]) == 0, (name, st)
    assert int(m.status()["validate"]["last_attempts"]) == 5


def test_reset_all_keeps_snooze():
    """重跑不解除静音。"""
    p = _tmp()
    m = _mgr(p)
    m.store.snooze("validate", "cb_holdings", "period", period="2026-06-30")
    m.store.set_status("validate", StateStatus.SNOOZED.value)
    m._refresh()
    m.reset_all()
    assert m.store.snoozes("validate"), "重跑不应清掉静音"


def test_all_settled_and_has_unacked_flags():
    p = _tmp()
    m = _mgr(p)
    for name in [x.name for x in STATES]:
        m.store.set_status(name, StateStatus.DONE.value)
    m._refresh()
    assert m.all_settled() and not m.has_unacked()

    m.store.set_status("validate", StateStatus.WAITING_ACK.value)
    m._refresh()
    assert not m.all_settled() and m.has_unacked()


# ---------------------------------------------------------------- 新鲜度 / 页面
# 原 `test_freshness_uses_given_asof` / `test_freshness_respects_lag_days` 已于
# 2026-11-18 删除：它们直接 import `causual.causual_core.freshness`，而那个模块
# 已经删掉（判定口径搬回数据层）。等价的断言现在在
# `tests/datahub/test_freshness_port.py`（`today=` 参考日、`lag_days` 宽限、
# `stale` vs `overdue` 两个布尔量）。causual 侧只剩"挑行 + 拼句子"，
# 由 `tests/causual/test_card_smoke.py` 用真实面板覆盖。
def test_ops_page_renders_with_grouped_messages():
    """运维页有多条消息时按组渲染，不能 500。

    **用临时库**：早期版本直接往真实库里插测试消息，污染了运维页。
    """
    import shutil
    import tempfile

    import service.app as app_mod
    from fastapi.testclient import TestClient

    tmp = Path(tempfile.mkdtemp()) / "ops.sqlite"
    OpsStore(tmp)                     # 建表
    old = app_mod.OPS_DB_PATH
    app_mod.OPS_DB_PATH = tmp
    try:
        s = OpsStore(tmp)
        # 必须在**一次** save_result 里写多条：分开写的话后一次会作废前一次，
        # 这正是「重跑清旧消息」的语义。
        s.save_result(
            "validate", StateStatus.WAITING_ACK.value,
            messages=[{"id": f"m-grp{i}", "level": "warning",
                       "text": f"告警 {i}", "state": "validate",
                       "key": f"tbl{i}", "period": "2026-11-04",
                       "created_at": "2026-11-04T10:00:00"} for i in range(3)],
            blocking_msg_id="m-grp0")
        r = TestClient(app_mod.app).get("/ops")
        assert r.status_code == 200, r.status_code
        assert r.text.index("<code>gap_check</code>") < r.text.index("<code>fetch</code>")
        assert r.text.index("<code>fetch</code>") < r.text.index("<code>validate</code>")
        assert "查漏" in r.text
        assert r.text.count("仅确认此条") == 3
        assert r.text.count("跳过此状态全部警告") == 1
        assert 'name="scope" value="state"' in r.text
        assert r.text.count("告警") >= 3
    finally:
        app_mod.OPS_DB_PATH = old
        shutil.rmtree(tmp.parent, ignore_errors=True)


def test_rerun_clears_stale_messages():
    """重跑后，上一轮的旧消息必须作废，不能一直挂在待办里。"""
    p = _tmp()
    store = OpsStore(p)

    # 上一轮：3 条不同 key 的消息
    old = [{"id": f"m-old{i}", "level": "warning", "text": f"旧告警 {i}",
            "state": "validate", "key": f"tbl{i}", "period": "2026-11-01",
            "created_at": "2026-11-01T10:00:00"} for i in range(3)]
    store.save_result("validate", StateStatus.WAITING_ACK.value,
                      messages=old, blocking_msg_id="m-old0")

    # 这一轮只产 1 条
    new = [{"id": "m-new", "level": "info", "text": "新的结果",
            "state": "validate", "created_at": "2026-11-02T10:00:00"}]
    store.save_result("validate", StateStatus.DONE.value,
                      messages=new, blocking_msg_id=None)

    unacked = [m["id"] for m in store.messages(unacked_only=True)
               if m["state"] == "validate"]
    assert unacked == ["m-new"], unacked
    assert len([m for m in store.messages() if m["state"] == "validate"]) == 4


def test_user_acked_message_survives_rerun():
    """用户确认过的消息不能被重跑冲掉。"""
    p = _tmp()
    store = OpsStore(p)
    store.save_result("validate", StateStatus.WAITING_ACK.value,
                      messages=[{"id": "m-u1", "level": "warning", "text": "x",
                                 "state": "validate", "key": "k",
                                 "created_at": "2026-11-01T10:00:00"}],
                      blocking_msg_id="m-u1")
    store.ack_message("m-u1", by="user", action="skip")
    store.save_result("validate", StateStatus.DONE.value,
                      messages=[{"id": "m-u2", "level": "info", "text": "y",
                                 "state": "validate", "created_at": "2026-11-02T10:00:00"}])
    acked = {m["id"]: m["ack_by"] for m in store.messages() if m["state"] == "validate"}
    assert acked["m-u1"] == "user", acked


def test_nonblocking_warning_does_not_stop_chain():
    """数据源抖动（非阻塞 WARNING）不该挡住后面的状态。"""
    p = _tmp()
    m = _mgr(p)
    m.services["datahub"].force_overdue = False   # 本用例只想验证"警告不挡路"，关掉逾期
    m.store.set_status("fetch", StateStatus.DONE.value)
    m._refresh()
    r = m.run()
    # fetch 自己会成功（FakeDS），重点是没有因为 warning 停住
    assert "generate_cards" in r, r
    assert r["generate_cards"]["status"] in ("done", "already_done", "warned"), r


def test_orphan_state_messages_purged():
    """状态被删掉后，它的旧消息不该一直挂在待办里。"""
    p = _tmp()
    store = OpsStore(p)
    store.save_result("manual_check", StateStatus.WAITING_ACK.value,
                      messages=[{"id": "m-ghost", "level": "warning", "text": "旧状态",
                                 "state": "manual_check", "key": "k",
                                 "created_at": "2026-11-01T10:00:00"}],
                      blocking_msg_id="m-ghost")
    m = _mgr(p)
    assert m.purge_orphan_messages() == 1
    assert not [x for x in store.messages(unacked_only=True)
                if x["state"] == "manual_check"]

def test_auto_alarm_is_delivered_when_fetch_succeeds():
    """抓取成功、但自动表没达期：**必须有人报**（以前 Fetch 提前返回、Validate 又只收手工表）。"""
    p = _tmp()
    m = _mgr(p)
    m.services["datahub"].auto_alarms = ("stock_daily",)
    m.store.set_status("fetch", StateStatus.DONE.value)
    m._refresh()

    r = m.run()
    assert r["validate"]["status"] == "waiting_ack", r
    warns = [x for x in m.store.messages(unacked_only=True) if x["level"] == "warning"]
    keys = {x["key"] for x in warns}
    assert "stock_daily" in keys, keys
    # 静音键是表名、period 是实际覆盖日 —— 与手工表同一粒度
    row = next(x for x in warns if x["key"] == "stock_daily")
    assert row["period"] == "2026-06-30", row


def test_ops_store_copies_legacy_once():
    with tempfile.TemporaryDirectory() as folder:
        legacy = Path(folder) / "legacy.sqlite"
        target = Path(folder) / "ops.sqlite"
        old = OpsStore(legacy)
        old.set_status("fetch", "running")
        old.log_run_start("run-1")
        old.snooze("fetch", "source", "period", period="2026-11-30")
        with closing(sqlite3.connect(legacy)) as con, con:
            con.execute("INSERT INTO ops_messages(id, level, text, created_at) VALUES ('m1', 'warning', 'test', '2026-12-01')")
            con.execute("CREATE TABLE finances (value TEXT)")
        before = legacy.read_bytes()
        new = OpsStore(target, legacy_path=legacy)
        for table in ("ops_state", "ops_messages", "ops_run_log", "ops_snooze"):
            with closing(sqlite3.connect(legacy)) as old_con, closing(sqlite3.connect(target)) as new_con:
                assert old_con.execute(f"SELECT * FROM {table}").fetchall() == new_con.execute(f"SELECT * FROM {table}").fetchall()
                assert new_con.execute("SELECT name FROM sqlite_master WHERE name='finances'").fetchone() is None
        new.set_status("fetch", "done")
        assert OpsStore(target, legacy_path=legacy).load_all()["fetch"]["status"] == "done"
        assert legacy.read_bytes() == before

def test_confirm_one_then_skip_state_without_running_it_again():
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    import service.app as web

    p = _tmp()
    mgr = _mgr(p)
    mgr.store.set_status("fetch", "done")
    assert mgr.run()["validate"]["status"] == "waiting_ack"
    mgr.store.set_status("fetch", "snoozed")
    before = mgr.store.state("validate")
    warnings = mgr.pending_messages()
    assert len(warnings) == 2
    jobs = []

    def fake_job(mode, resume_after=None):
        try:
            jobs.append(mgr.run(resume_after=resume_after))
        finally:
            web.RUN_LOCK.release()

    class InlineThread:
        def __init__(self, target, args, daemon):
            self.target, self.args = target, args

        def start(self):
            self.target(*self.args)

    app = TestClient(web.app, follow_redirects=False)
    with patch.object(web, "_manager", return_value=mgr), patch.object(web, "threading",
             type("InlineThreadModule", (), {"Thread": InlineThread})), patch.object(web, "_run_job", fake_job):
        first, second = warnings
        response = app.post("/task/confirm", data={"msg_id": second["id"], "action": "ack"})
        assert response.status_code == 303 and response.headers["location"] == "/ops"
        assert not jobs and mgr.status()["validate"]["state"] == "waiting_ack"
        assert mgr.status()["validate"]["blocking_msg_id"] == first["id"]
        response = app.post("/task/confirm", data={
            "msg_id": first["id"], "action": "skip", "scope": "state", "remind_at": "once"})
        assert response.status_code == 303 and response.headers["location"] == "/ops?started=1"
    assert len(jobs) == 1 and jobs[0]["validate"]["status"] == "skipped"
    assert jobs[0]["fetch"]["status"] == "already_done"
    assert not mgr.pending_messages() and not mgr.store.snoozes("validate")
    after = mgr.store.state("validate")
    assert before and after and before["attempts"] == after["attempts"]
    assert mgr.run()["validate"]["status"] == "waiting_ack"


def test_skip_group_uses_individual_keys_and_does_not_skip_other_states():
    mgr = _mgr(_tmp())
    mgr.store.set_status("fetch", "done")
    mgr.run()
    mgr.store.save_result("generate_cards", "blocked", blocking_msg_id="m-error-other",
                          messages=[{"id": "m-error-other", "state": "generate_cards",
                                     "level": "error", "text": "留在原状态"}])
    warns = [row for row in mgr.pending_messages() if row["state"] == "validate"]
    assert len(warns) == 2
    result = mgr.ack(warns[0]["id"], "skip", remind_at="days:3", all_in_state=True)
    assert result["resolved"] == 2 and result["remaining"] == 0 and result["resume"]
    assert {m["key"] for m in mgr.store.snoozes("validate")} == {w["key"] for w in warns}
    assert not mgr.ack("m-error-other", "skip", all_in_state=True)["ok"]
    assert [m["id"] for m in mgr.pending_messages()] == ["m-error-other"]


def test_existing_muted_warning_is_not_in_pending_group():
    mgr = _mgr(_tmp())
    mgr.store.set_status("fetch", "done")
    mgr.run()
    warn, other = mgr.pending_messages()
    mgr.store.snooze("validate", warn["key"], "period", period=warn["period"])
    assert [m["id"] for m in mgr.pending_messages()] == [other["id"]]
    assert not mgr.ack(warn["id"], "skip", all_in_state=True)["ok"]
    result = mgr.ack(other["id"], "ack")
    assert result["resume"] and not mgr.pending_messages()
    assert len(mgr.store.snoozes("validate")) == 1


def test_validate_only_blocks_actionable_recent_dates_and_keys_each_table():
    class Partial(FakeDS):
        def check(self):
            return pd.DataFrame([
                {"name": "not_due", "issues": "近期缺 1 期 / 2026-12-20", "actionable_missing": []},
                {"name": "due", "issues": "近期缺 2 期 / 2026-12-13, 2026-12-20",
                 "actionable_missing": ["2026-12-13"]},
            ])

    port = Partial()
    port.force_overdue = False
    mgr = _mgr(_tmp(), ds=port)
    mgr.store.set_status("fetch", "done")
    assert mgr.run()["validate"]["status"] == "waiting_ack"
    warnings = mgr.pending_messages()
    assert len(warnings) == 1
    assert warnings[0]["key"] == "gap:due" and warnings[0]["period"] == "2026-12-13"
    assert "2026-12-20" not in warnings[0]["text"]


def test_legacy_settled_and_interrupted_read_only_state():
    from service.ops.states import STATES

    m = Manager(STATES, services=ServiceBag(), db_path=_tmp())
    for state in STATES[1:]:
        m.store.set_status(state.name, "done")
    assert m.all_settled() and not m.has_unacked()
    m.store.set_status("gap_check", "running")
    assert not m.has_interrupted_write()
    m.recover()
    assert m.status()["gap_check"]["state"] == "pending"
    assert not m.has_unacked()
    m.store.set_status("fetch", "running")
    assert m.has_interrupted_write()


def test_web_run_runs_gap_check_before_fetch_and_does_not_wait_for_ack():
    from unittest.mock import Mock, patch
    from fastapi.testclient import TestClient
    from service.ops.states import STATES
    from types import SimpleNamespace
    import service.app as web

    calls = []
    port = Mock()
    def fail_read(**_):
        calls.append("coverage")
        raise RuntimeError("fixture")
    def fetch(**_):
        calls.append("fetch")
        return SimpleNamespace(success=True, details=[], window_complete=True, summary=lambda: "ok")
    port.source_coverage.side_effect = fail_read
    port.run_update.side_effect = fetch
    port.data_health.return_value = []
    port.check.return_value = None
    manager = Manager(STATES, services=ServiceBag({"datahub": port}), db_path=_tmp())
    # Fixture isolates the state-machine entry from unrelated portfolio computation.
    for state in STATES[3:]:
        manager.store.set_status(state.name, "done")
    class InlineThread:
        def __init__(self, target, args, daemon):
            self.target, self.args = target, args
        def start(self):
            self.target(*self.args)
    with (patch.object(web, "_manager", return_value=manager),
          patch.object(web, "threading", type("Inline", (), {"Thread": InlineThread})),
          TestClient(web.app, follow_redirects=False) as client):
        assert client.post("/task/run", data={"mode": "run"}).status_code == 303
        page = client.get("/ops")
        assert page.status_code == 200
        assert page.text.index("<code>gap_check</code>") < page.text.index("<code>fetch</code>")
    assert calls == ["coverage", "fetch"]
    assert [row["state"] for row in manager.status().values()] == ["done"] * 5
    assert not manager.has_unacked()
