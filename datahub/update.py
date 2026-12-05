"""注册来源的计划更新和分批回填。"""

from __future__ import annotations

import argparse
import sqlite3

import pandas as pd

from datahub import ROOT
from datahub.core.conn import connect
from datahub.core.schema import DATA_DDL
from datahub.core import write
from datahub.core.metadata_maintenance import ensure_metadata, refresh_metadata
from datahub.registration import BUSINESS_TARGET, Registry, Schedule, Source, load_registry
from datahub.sources.api.ashare import QuotaExhausted

MISSING_DIR = ROOT / "data" / "missing"


def _period_end(freq: str, today: pd.Timestamp, lag: int) -> pd.Timestamp | None:
    """按发布滞后计算最近一个应覆盖的已结束周、月、季或年。"""
    t = today - pd.Timedelta(days=max(int(lag), 0))
    f = str(freq or "D").upper()
    if f == "W":
        return (t - pd.Timedelta(days=t.weekday() + 1)).normalize()
    if f == "M":
        return (t.replace(day=1) - pd.Timedelta(days=1)).normalize()
    if f == "Q":
        q_start = t.replace(month=((t.month - 1) // 3) * 3 + 1, day=1)
        return (q_start - pd.Timedelta(days=1)).normalize()
    if f == "Y":
        return pd.Timestamp(year=t.year - 1, month=12, day=31)
    return None


def _last_synced(con: sqlite3.Connection, table: str) -> pd.Timestamp | None:
    try:
        row = con.execute("SELECT last_at FROM sync_log WHERE name=?", (table,)).fetchone()
    except sqlite3.OperationalError:
        return None
    return pd.Timestamp(row[0]) if row and row[0] else None


def _period_of(day: object, freq: str) -> pd.Period | None:
    """日期 → 所属周、月、季或年。

    为什么不能直接比日期：`cn_money` 写的 `m1_*` 用**月初标签**（`2026-10-01` 代表 10 月），
    而"应到"是期末（`2026-10-31`）。直接比大小会把"已有 10 月数据"判成未覆盖 → 反复抓。
    比较**所属期**，月初 / 月末标签同属一期。
    """
    if day is None or str(day).strip() == "":
        return None
    rule = {"M": "M", "Q": "Q", "Y": "Y", "W": "W"}.get(freq.upper())
    return pd.Timestamp(str(day)[:10]).to_period(rule) if rule else None


def _source_due(con: sqlite3.Connection, schedule: Schedule, tables: list[str],
                today: pd.Timestamp, *, sparse_days: int = 30) -> tuple[bool, list[str], str]:
    """**这个源**现在该不该调：任一张表"应到而未到" → 调一次。

    返回 `(due, triggered_by, why)`：

    - `triggered_by` 列出需要抓取的表。由事件间隔触发时可以为空。
    - `why` 记录已覆盖的日期或事件间隔，包括间隔已到期的情形。
    """
    triggered: list[str] = []
    covered: list[tuple[str, object, object]] = []
    oldest_sparse: pd.Timestamp | None = None
    sparse_days_eff = int(schedule.min_interval_days or sparse_days)

    for t in tables:
        row = con.execute("SELECT freq, lag_days, end_date FROM metadata WHERE name=?",
                          (t,)).fetchone()
        if row is None:                    # 还没元数据 = 首次
            triggered.append(t)
            continue
        freq = str(row[0] or "D").upper()
        lag, end = int(row[1] or 0), row[2]

        if freq == "D":
            triggered.append(t)
            continue
        if freq in ("SPARSE", "EVENT"):
            last = _last_synced(con, t)
            if last is None:
                triggered.append(t)
            elif oldest_sparse is None or last < oldest_sparse:
                oldest_sparse = last
            continue
        exp = _period_end(freq, today, lag)
        if exp is None:
            triggered.append(t)
            continue
        have, need = _period_of(end, freq), _period_of(exp, freq)
        if have is not None and need is not None and have >= need:
            covered.append((t, end, exp))
        else:
            triggered.append(t)

    if triggered:
        return True, triggered, ""
    if oldest_sparse is not None:          # 周期表均已覆盖，按最早的事件表同步时间判定
        age = (today - oldest_sparse.normalize()).days
        why = f"{age} 天前抓过（间隔 {sparse_days_eff} 天）"
        return (age >= sparse_days_eff), [], why
    if covered:
        t, end, exp = covered[0]
        return False, [], f"已覆盖 {t}={end}（应到 {exp.date()}）"
    return True, list(tables), ""


def _still_behind(con: sqlite3.Connection, tables: list[str],
                  today: pd.Timestamp) -> list[str]:
    """调用之后**仍落后**的表（列全空 / 最新有效值停在旧期）。

    用来如实报"调用了但没补齐"：只报落后的表名，不拿总行数冒充每表成果。
    """
    behind: list[str] = []
    for t in tables:
        row = con.execute("SELECT freq, lag_days FROM metadata WHERE name=?", (t,)).fetchone()
        if row is None:
            # 还没有 metadata（首次）→ 不知道"应到"是什么，**不算落后**
            # （`_ensure_meta` 会在本轮收尾补上）
            continue
        freq = str(row[0] or "D").upper()
        if freq in ("D", "SPARSE", "EVENT"):
            continue                      # 这两类不按"当期"判
        exp = _period_end(freq, today, int(row[1] or 0))
        if exp is None:
            continue
        # **用表里实际的最新日期**：metadata 的 end_date 要等本轮收尾才刷新，
        # 拿它判"是否补齐"会把刚写进去的数据当成没写。
        try:
            latest = con.execute(f'SELECT MAX(date) FROM "{t}"').fetchone()[0]
        except sqlite3.OperationalError:
            latest = None
        have, need = _period_of(latest, freq), _period_of(exp, freq)
        if have is None or (need is not None and have < need):
            behind.append(t)
    return behind


def _mark_synced(con: sqlite3.Connection, table: str, *, commit: bool = True) -> None:
    con.execute("INSERT OR REPLACE INTO sync_log(name, last_at) VALUES (?,?)",
                (table, pd.Timestamp.now().isoformat(timespec="seconds")))
    if commit:
        con.commit()


def _apply_note(con: sqlite3.Connection, source: Source, schedule: Schedule, tables: list[str]) -> None:
    """把 Source.note / kind 落到 metadata。"""
    for t in tables:
        row = con.execute("SELECT note FROM metadata WHERE name=?", (t,)).fetchone()
        if row is None:
            continue
        note = schedule.note or row[0] or ""
        if source.method == "file" and "手工" not in str(note):
            note = f"手工维护；{note}" if note else "手工维护"
        con.execute("UPDATE metadata SET note=? WHERE name=?", (note, t))


def run(start: str = "2000-01-01", end: str | None = None,
        only: list[str] | None = None, dry_run: bool = False,
        force: bool = False,
        param_override: dict[str, str] | None = None,
        today: str | None = None, *, registry: Registry | None = None) -> pd.DataFrame:
    """跑一轮更新。

    `today`：可指定"今天是哪天"（默认现在）。**测试必须传**，否则结论随真实日期漂。
    `param_override`：**只影响本轮**的源参数覆盖（CLI 是 `--param k=v`）。
    用途是限量验证：`--only shares_history --param max_codes=20` 只抓 20 只跑通链路，
    不改注册值。
    """
    end = end or str(pd.Timestamp.today().date())
    active_registry = registry if registry is not None else load_registry()
    schedules = list(active_registry.scheduled_sources())
    picked = [(source, dataset, schedule) for source, dataset, schedule in schedules if schedule.enabled]
    if only:
        known = {name for _, dataset, _ in schedules
                 for name in (*dataset.tables, "|".join(dataset.tables))}
        unknown = [table for table in only if table not in known]
        if unknown:
            from datahub.registration import hint_for

            lines = []
            for table in unknown:
                hint = hint_for(table)
                if hint:
                    lines.append(f"  {table!r} 是**手工导入表**（不在 SOURCES 里）。{hint}")
                else:
                    lines.append(f"  {table!r} 不是已知表。当前 SOURCES：{sorted(known)}")
            raise ValueError("update --only 里有无法更新的表：\n" + "\n".join(lines))
        picked = [(source, dataset, schedule) for source, dataset, schedule in schedules
                  if any(table in only for table in dataset.tables)]
        for _, dataset, schedule in picked:
            if schedule.frozen:
                print(f"  [warn] {'|'.join(dataset.tables)} 标记为「有意停更」（frozen=True），仍按你的点名执行")

    con = None if dry_run else (
        connect() if registry is None else connect(active_registry.targets[BUSINESS_TARGET])
    )
    if con is not None:
        con.executescript(DATA_DDL)
        write.ensure_tables(con, sorted({table for _, dataset, _ in picked for table in dataset.tables}))

    results = []
    today = (pd.Timestamp(today).normalize() if today
             else pd.Timestamp.today().normalize())
    for source, dataset, schedule in picked:
        tables = list(dataset.tables)
        table_group = "|".join(tables)

        # **按该源全部表判断**：任一张"应到而未到"就调一次；全覆盖才跳过
        triggered: list[str] = list(tables)
        why = ""
        if con is not None and not force:
            due, triggered, why = _source_due(con, schedule, tables, today)
            if not due:
                print(f"  {tables[0]:22s} 跳过  {why}")
                results.append({"table": table_group, "status": "跳过", "rows": 0, "msg": why,
                                "tables": tables, "triggered_by": [], "partial": [],
                                "_called": False})
                continue

        # 失败时如实报"卡在哪一步"：source（还没拿到数据）→ data（写入）→ sync（同步记录）
        committed: dict[str, int] = {}     # 本次**真正 commit 成功**的表 → 行数
        stage = "source"
        try:
            # transient 失败（网络抖动）**先重试 2 次**（1s/3s）再判失败
            from datahub.sources.retry import call_with_retry

            _params = {**source.params, **(param_override or {})}
            obj = call_with_retry(
                lambda: source.fetch(start=start, end=end, table=tables[0], **_params),
                on_retry=lambda n, exc: print(
                    f"  {tables[0]:22s} 第 {n} 次重试（{type(exc).__name__}）"))

            # 源合法地"今天没数据"会返回空表。
            #  **明确确认无新增**（`declares_unchanged`）→ `无新增` + 推进 sync_log；
            #  否则 → `跳过` + **不推进**（盘中空、盘后重跑要能真抓）。
            if obj is None or (hasattr(obj, "__len__") and len(obj) == 0):
                if schedule.declares_unchanged and not dry_run:
                    # **一个同步单元**：全部 `sync_log` 写完后一次提交，
                    # 否则第二张表失败时第一张已经推进（跨表不一致）。
                    stage = "sync"
                    try:
                        for t in tables:
                            _mark_synced(con, t, commit=False)
                        con.commit()
                    except Exception:  # noqa: BLE001
                        try:
                            con.rollback()
                        except Exception:  # noqa: BLE001
                            pass
                        raise
                    msg = "源确认无新增"
                    print(f"  {tables[0]:22s} 无新增  {source.fetch.__name__}")
                    results.append({"table": table_group, "status": "无新增", "rows": 0,
                                    "msg": msg, "tables": tables,
                                    "triggered_by": triggered, "partial": [],
                                    "_called": True})
                else:
                    msg = "本次返回空，原因未确认（下次仍会尝试）"
                    print(f"  {tables[0]:22s} 跳过  {msg}  {source.fetch.__name__}")
                    results.append({"table": table_group, "status": "跳过", "rows": 0, "msg": msg,
                                    "tables": tables, "triggered_by": triggered,
                                    "partial": [], "_called": True})
                continue

            if not dry_run and dataset.write_table is not None:
                from datahub import pipeline

                stage = "data"
                try:
                    parser = (active_registry.resolve_parser(dataset.id, None, source.parser_id)
                              if source.output == "raw" else None)
                    execution = pipeline.execute(dataset, con, pipeline.Input(source.output, obj, parser=parser),
                                                 mode="daily", end=end)
                except pipeline.IntakeError as exc:
                    committed.update(exc.committed)
                    stage = "data" if exc.stage == "write" else exc.stage
                    raise exc.__cause__ or exc
                committed.update(execution.committed)
                stage = "sync"
                for table in tables:
                    _mark_synced(con, table, commit=False)
                _apply_note(con, source, schedule, tables)
                con.commit()
                partial = _still_behind(con, tables, today)
                msg = "仍未覆盖：" + "、".join(partial) if partial else ""
                if len(tables) > 1:
                    msg = f"拆分为 {len(tables)} 表；" + (msg or "全部覆盖")
                count = sum(committed.values())
                print(f"  {table_group:22s} +{count:5d} 行  {source.fetch.__name__}")
                results.append({"table": table_group, "status": "ok", "rows": count,
                                "committed": committed, "msg": msg, "tables": tables,
                                "triggered_by": triggered, "partial": partial, "_called": True})
                continue

            # ---- 多表源：逐表写、**逐表 commit**；某表失败 → 如实报 partial ----
            if isinstance(obj, pd.DataFrame) and len(tables) > 1:
                lack = [t for t in tables if t not in obj.columns]
                if lack:
                    raise KeyError(f"{source.fetch.__name__} 返回的列里没有 {lack}；"
                                   f"实际列 {list(obj.columns)}")
                try:
                    for t in tables:
                        if dry_run:
                            print(f"  [dry] {t:22s} single {len(obj[t].dropna()):5d} 行  "
                                  f"{source.fetch.__name__}#{t}")
                            committed[t] = int(len(obj[t].dropna()))
                        else:
                            n = write.write_multi(con, t, obj[t], end)
                            con.commit()          # 逐表提交：后表失败时前表已落库
                            committed[t] = n
                            print(f"  {t:22s} single +{committed[t]:5d} 行  {source.fetch.__name__}#{t}")
                except Exception as exc:  # noqa: BLE001
                    # **部分提交**：已 commit 的表留着，回滚当前未提交的写入，
                    # 如实报 `committed` / `rows`（失败时也带上已提交的行数），
                    # `partial` 仍是"仍未覆盖"的表；**不推进 sync_log**（下次重试）。
                    try:
                        con.rollback()
                    except Exception:  # noqa: BLE001
                        pass
                    from datahub.sources.retry import classify_error

                    done = sum(committed.values())
                    partial = _still_behind(con, tables, today)
                    msg = (f"部分提交：已写入 {'、'.join(f'{k}={v}' for k, v in committed.items()) or '无'}；"
                           f"失败 {type(exc).__name__}: {str(exc)[:100]}")
                    results.append({"table": table_group, "status": "失败", "rows": done,
                                    "msg": msg, "kind": classify_error(exc),
                                    "tables": tables, "triggered_by": triggered,
                                    "committed": committed, "partial": partial,
                                    "_called": True})
                    print(f"  {table_group:22s} 失败（部分提交 {done} 行）  {msg}")
                    if not dry_run:
                        MISSING_DIR.mkdir(parents=True, exist_ok=True)
                        with (MISSING_DIR / "update_failures.log").open(
                                "a", encoding="utf-8") as f:
                            f.write(f"[{pd.Timestamp.now():%Y-%m-%d %H:%M}] {table_group}\t{msg}\n")
                    continue
                if not dry_run:
                    # **同步单元**：`_mark_synced` / `_apply_note` 都不各自提交，
                    # 由这里一次提交——否则会把别的源的挂起写入顺手带进去。
                    stage = "sync"
                    for t in tables:
                        _mark_synced(con, t, commit=False)
                    _apply_note(con, source, schedule, tables)
                    con.commit()
                    stage = "done"
                partial = [] if dry_run else _still_behind(con, tables, today)
                results.append({"table": table_group, "status": "dry" if dry_run else "ok",
                                "rows": sum(committed.values()), "committed": committed,
                                "msg": f"拆分为 {len(tables)} 表；" +
                                       ("仍未覆盖：" + "、".join(partial) if partial else "全部覆盖"),
                                "tables": tables, "triggered_by": triggered,
                                "partial": partial, "_called": True})
                continue

            if schedule.shape in ("long", "static", "eav"):
                writer = (write.write_long if schedule.shape == "long"
                          else write.write_eav if schedule.shape == "eav" else write.write_static)
                if dry_run:
                    print(f"  [dry] {tables[0]:22s} {schedule.shape:6s} {len(obj):5d} 行  {source.fetch.__name__}")
                    results.append({"table": table_group, "status": "dry", "rows": len(obj),
                                    "msg": "", "tables": tables,
                                    "triggered_by": triggered, "partial": [],
                                    "_called": True})
                    continue
                # 数据单元：writer 不提交，由这里提交
                stage = "data"
                con.execute("BEGIN")
                n = writer(con, tables[0], obj)
                con.commit()                  # 数据单元：**先提交，成功了才计数**
                committed[tables[0]] = n
                # 同步单元：sync_log + note 同一次提交
                stage = "sync"
                _mark_synced(con, tables[0], commit=False)
                _apply_note(con, source, schedule, tables)
                con.commit()
                print(f"  {tables[0]:22s} {schedule.shape:6s} +{n:5d} 行  {source.fetch.__name__}")
                partial = _still_behind(con, tables, today)
                results.append({"table": table_group, "status": "ok", "rows": n,
                                "committed": committed,
                                "msg": (f"仍未覆盖：{'、'.join(partial)}" if partial else ""),
                                "tables": tables, "triggered_by": triggered,
                                "partial": partial, "_called": True})
                continue

            kind = "multi" if isinstance(obj, pd.DataFrame) else "single"
            if dry_run:
                print(f"  [dry] {tables[0]:22s} {kind:6s} {len(obj):5d} 行  {source.fetch.__name__}")
                results.append({"table": table_group, "status": "dry", "rows": len(obj), "msg": "",
                                "tables": tables, "triggered_by": triggered,
                                "partial": [], "_called": True})
                continue
            # 数据单元：`_write` 自己不提交，这里提交（立刻释放写锁：
            # 源函数内部可能还要读库）
            stage = "data"
            n = write.write_multi(con, tables[0], obj, end)
            con.commit()                  # 数据单元：先提交，成功了才计数
            committed[tables[0]] = n
            # 同步单元
            stage = "sync"
            _mark_synced(con, tables[0], commit=False)
            _apply_note(con, source, schedule, tables)
            con.commit()
            print(f"  {tables[0]:22s} {kind:6s} +{n:5d} 行  {source.fetch.__name__}")
            partial = _still_behind(con, tables, today)
            results.append({"table": table_group, "status": "ok", "rows": n,
                            "committed": committed,
                            "msg": (f"仍未覆盖：{'、'.join(partial)}" if partial else ""),
                            "tables": tables, "triggered_by": triggered,
                            "partial": partial, "_called": True})
        except Exception as e:  # noqa: BLE001
            from datahub.sources.retry import classify_error

            # **事务收尾**：回滚当前未提交单元；已提交的数据/同步记录保留
            if con is not None:
                try:
                    con.rollback()
                except Exception:  # noqa: BLE001
                    pass
            detail = f"{type(e).__name__}: {str(e)[:120]}"
            done = sum(committed.values())
            if stage == "data":
                msg = f"写入失败（本次未提交部分已回滚）：{detail}"
            elif stage == "sync":
                msg = f"数据已提交；写同步记录失败：{detail}"
            else:
                msg = detail
            # `kind`：`transient`（网络/超时/5xx/限流）还是 `structural`（其余）。
            # 上层据此决定"降级成 warn"还是"报 error"——**拿不准归 structural**。
            partial = [] if con is None else _still_behind(con, tables, today)
            results.append({"table": table_group, "status": "失败", "rows": done, "msg": msg,
                            "kind": classify_error(e), "stage": stage,
                            "committed": dict(committed), "tables": tables,
                            "triggered_by": triggered, "partial": partial, "_called": True})
            print(f"  {table_group:22s} 失败  {msg}")
            if not dry_run:
                MISSING_DIR.mkdir(parents=True, exist_ok=True)
                with (MISSING_DIR / "update_failures.log").open("a", encoding="utf-8") as f:
                    f.write(f"[{pd.Timestamp.now():%Y-%m-%d %H:%M}] {table_group}\t{msg}\n")

    if con is not None:
        # 收尾的元数据刷新是**独立单元**：数据早已提交，失败只影响"表清单/行数"的准确性。
        # 用 `stage="meta"` 单独报出来，不与数据失败混为一谈。
        try:
            # **同一个事务**：建/补 metadata 行 + 刷新起止日期，要么都生效要么都不生效
            ensure_metadata(con, commit=False)
            n = refresh_metadata(con, commit=False)
            con.commit()
            print(f"\n元数据刷新：{n} 张表")
        except Exception as exc:  # noqa: BLE001
            try:
                con.rollback()
            except Exception:  # noqa: BLE001
                pass
            msg = f"元数据刷新失败（数据已提交）：{type(exc).__name__}: {str(exc)[:120]}"
            results.append({"table": "<metadata>", "status": "失败", "rows": 0, "msg": msg,
                            "kind": "structural", "stage": "meta", "committed": {},
                            "tables": [], "triggered_by": [], "partial": [],
                            "_called": True})
            print(f"  [warn] {msg}")
        finally:
            con.close()

    return pd.DataFrame(results)


def backfill(table: str, *, chunk_calls: int = 10, registry: Registry | None = None, **kw) -> dict:
    """**逐批落库**地跑一个源（只对"一次抓一批"的源有意义）。

    和 `run()` 的区别：`run()` 是"源函数全部返回后写一次"，中途被杀就颗粒无收
    （100 次调用、1000 只全白抓）。这里每落一批就
    `write_long` + `commit`，中断只丢最后不足一批的部分。

    续跑不靠状态：源函数本身只抓"库里还没有的 code"，重跑自然接着补。
    `kw` 透传给源函数（如 `max_calls=` / `max_codes=` / `chunk_codes=`）。
    """
    active_registry = registry if registry is not None else load_registry()
    candidates = {dataset.tables[0]: (source, schedule)
                  for source, dataset, schedule in active_registry.scheduled_sources()
                  if len(dataset.tables) == 1 and (schedule.backfill is not None or schedule.shape == "long")}
    if table not in candidates:
        raise KeyError(f"没有可回填表 {table!r}；可用：{list(candidates)}")
    source, schedule = candidates[table]
    fetch = schedule.backfill if schedule.backfill is not None else source.fetch

    con = connect() if registry is None else connect(active_registry.targets[BUSINESS_TARGET])
    con.executescript(DATA_DDL)
    ensure_metadata(con)                    # flush 里要写 sync_log，先保证表在
    written = [0]
    chunks = [0]

    def flush(df: pd.DataFrame) -> None:
        if not isinstance(df, pd.DataFrame) or df.empty:
            return
        # **一批 = 一个事务**：数据 + `sync_log` 一次提交（中断后"跑到哪了"是准的）；
        # metadata 的起止日/行数是**独立单元**，失败只 warn，不回滚已落库的数据。
        try:
            con.execute("BEGIN")
            n = write.write_long(con, table, df)
            _mark_synced(con, table, commit=False)
            con.commit()              # **一批 = 一个事务**；提交成功了才计数
        except Exception:  # noqa: BLE001
            try:
                con.rollback()
            except Exception:  # noqa: BLE001
                pass
            print(f"  [warn] 第 {chunks[0] + 1} 批提交失败（已回滚）：本批行数不计、sync_log 不推进")
            raise
        written[0] += n
        chunks[0] += 1
        try:
            refresh_metadata(con, commit=False)
            con.commit()
        except Exception as exc:  # noqa: BLE001
            try:
                con.rollback()
            except Exception:  # noqa: BLE001
                pass
            print(f"  [warn] 落库后刷新元数据失败（数据已提交）：{type(exc).__name__}: {exc}")
        print(f"  落库第 {chunks[0]} 批：累计 {written[0]} 行")

    try:
        try:
            rest = fetch(table=table, on_chunk=flush,
                         chunk_calls=chunk_calls, **source.params, **kw)
            flush(rest)                      # 收尾：最后不足一批的行
        except QuotaExhausted as exc:
            # 额度用完是确定性的：不再重试、也不让异常冒出去，
            # 把已经落库的部分留下，明天续跑（续跑只看"库里缺哪些 code"）。
            print(f"  {table}：{exc}")
            print(f"  {table}：今日额度用完，本次已落库 {written[0]} 行；明天续跑")
        if not written[0]:
            print(f"  {table}：这次没有可抓的（库里已齐 / 上游无数据 / 额度用完）")
            return {"table": table, "rows": 0, "chunks": 0}
        _apply_note(con, source, schedule, [table])
        return {"table": table, "rows": written[0], "chunks": chunks[0]}
    finally:
        # 收尾必须无条件做：数据可能已经变了（部分落库后被打断/额度用完），
        # 而 `metadata.n_rows` 和 `sync_log.last_at` 留在旧值就是"看起来有、其实是旧的"
        # （否则 /data 页会显示 84 行、实际库里 900 行）。
        try:
            # 此时没有挂起写入，`_ensure_meta` 自己提交是安全的
            ensure_metadata(con, commit=True)
            refresh_metadata(con, commit=False)
            if written[0]:
                _mark_synced(con, table, commit=False)
            con.commit()
        except Exception as exc:  # noqa: BLE001
            try:
                con.rollback()
            except Exception:  # noqa: BLE001
                pass
            print(f"  [warn] 收尾刷新失败（数据已逐批提交）：{type(exc).__name__}: {exc}")
        con.close()

def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2000-01-01", help="起始日期")
    ap.add_argument("--end", default=None, help="截止日期（默认今天）")
    ap.add_argument("--only", default=None, help="只更新这些表，逗号分隔")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--force", action="store_true", help="忽略频率判断，强制更新")
    ap.add_argument("--param", action="append", default=[], metavar="KEY=VALUE",
                    help="临时覆盖源参数（可重复）——限量验证用，"
                         "如 --param max_codes=20")
    ap.add_argument("--backfill", default=None,
                    help="逐批落库地回填这张表；配合 --max-calls")
    ap.add_argument("--max-calls", type=int, default=100,
                    help="--backfill 时本轮最多打几次接口（默认 100 = 专业版日额度）")
    ap.add_argument("--chunk-calls", type=int, default=10,
                    help="--backfill 时每几次接口落一次库（默认 10）")
    a = ap.parse_args(argv)
    params: dict[str, str] = {}
    for kv in a.param:
        k, _, v = kv.partition("=")
        if not k:
            ap.error(f"--param 需要 KEY=VALUE，收到 {kv!r}")
        params[k.strip()] = v.strip()
    if a.backfill:
        print(backfill(a.backfill, chunk_calls=a.chunk_calls, max_calls=a.max_calls))
        return 0
    df = run(start=a.start, end=a.end,
             only=[x.strip() for x in a.only.split(",")] if a.only else None,
             dry_run=a.dry_run, force=a.force,
             param_override=params or None)
    print("\n汇总：")
    print(df.groupby("status").size().to_string())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
