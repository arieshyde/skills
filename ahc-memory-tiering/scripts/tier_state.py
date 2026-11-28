#!/usr/bin/env python3
"""三层记忆整理状态工具（ahc-memory-tiering）。

功能：
  判定到期层（只读）        --memory-dir DIR [--today YYYY-MM-DD]
  写回某层状态（按字段合并） --memory-dir DIR --mark TIER --date YYYY-MM-DD [--today YYYY-MM-DD]
  自测                      --selftest

仅用 Python 3 标准库；不发起网络请求。
退出码：0 正常；2 状态损坏、目录或参数非法、读写失败。
"""
import argparse
import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path

# 各层触发间隔（天）：今天 - 最后触发日期 >= 间隔 即到期
TIERS = {"daily": 1, "monthly": 7, "permanent": 14, "cleanup": 14, "learnings": 3}
DAILY_BATCH_LIMIT = 3  # daily 层单次最多处理天数
STATE_NAME = "sync-state.json"


def parse_date(s):
    try:
        return dt.date.fromisoformat(s)
    except (ValueError, TypeError):
        raise ValueError(f"非法日期: {s!r}（要求 YYYY-MM-DD）")


def require_memory_dir(memory_dir):
    p = Path(memory_dir)
    if not p.is_dir():
        raise ValueError(f"memory 目录不存在或不是目录: {p}；先核对工作区路径，确认首次使用后再创建")
    return p


def load_state(memory_dir):
    """返回 (state_dict, status)。status: ok / missing。目录或状态异常时抛 ValueError。"""
    p = require_memory_dir(memory_dir) / STATE_NAME
    if not p.exists():
        return {}, "missing"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("状态文件顶层不是对象")
        for k, v in data.items():
            if k in TIERS:
                parse_date(v)
        return data, "ok"
    except (ValueError, OSError) as e:
        raise ValueError(f"状态文件损坏或不可读: {p}（{e}）；请从备份恢复或按各层最近产出日期重建")


def compute_due(state, today):
    """纯函数：给定状态与今天，返回到期清单与备注。"""
    due, notes = [], []
    yesterday = today - dt.timedelta(days=1)
    for tier, gap in TIERS.items():
        last = state.get(tier)
        if last is None:
            due.append({"tier": tier, "range_start": None, "range_end": yesterday.isoformat(),
                        "batch_end": None, "mark_after_run": today.isoformat()})
            notes.append(f"{tier}: 无状态记录，视为首次运行，区间从最早可用源文件起算")
            continue
        last_d = parse_date(last)
        if last_d > today:
            notes.append(f"{tier}: 状态日期 {last} 晚于今天，疑似时钟回拨或时区迁移，不触发，请核对")
            continue
        if (today - last_d).days < gap:
            continue
        item = {"tier": tier, "range_start": last, "range_end": yesterday.isoformat(),
                "batch_end": None, "mark_after_run": today.isoformat()}
        if tier == "daily":
            span = (yesterday - last_d).days + 1
            if span > DAILY_BATCH_LIMIT:
                batch_end = last_d + dt.timedelta(days=DAILY_BATCH_LIMIT - 1)
                item["batch_end"] = batch_end.isoformat()
                item["mark_after_run"] = (batch_end + dt.timedelta(days=1)).isoformat()
                notes.append(f"daily: 区间 {span} 天超过 {DAILY_BATCH_LIMIT} 天，本次只处理至 {batch_end}，余量下次继续")
        due.append(item)
    return due, notes


def atomic_write_json(path, data):
    """同目录临时文件加原子替换，避免中断留下半个 JSON。"""
    tmp_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=str(path.parent),
            prefix=STATE_NAME + ".", suffix=".tmp", delete=False
        ) as f:
            tmp_name = f.name
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp_name, path)
    finally:
        if tmp_name and os.path.exists(tmp_name):
            os.unlink(tmp_name)


def mark(memory_dir, tier, date_str, today=None):
    if tier not in TIERS:
        raise ValueError(f"未知层名: {tier!r}（可选: {', '.join(TIERS)}）")
    mark_date = parse_date(date_str)
    today_date = parse_date(today) if today else dt.date.today()
    if mark_date > today_date:
        raise ValueError(f"状态日期 {mark_date} 晚于本次整理日期 {today_date}；请先核对系统时间")
    state, _ = load_state(memory_dir)  # 目录异常或状态损坏时抛错，拒绝写回
    state[tier] = mark_date.isoformat()
    atomic_write_json(require_memory_dir(memory_dir) / STATE_NAME, state)
    return state


def selftest():
    with tempfile.TemporaryDirectory() as tmp:
        mem = Path(tmp) / "memory"
        mem.mkdir()
        today = dt.date(2026, 11, 28)
        # 1. 状态缺失：五层全部到期
        state, status = load_state(mem)
        assert status == "missing"
        due, _ = compute_due(state, today)
        assert {d["tier"] for d in due} == set(TIERS)
        # 2. 同日幂等：daily=今天 不触发
        mark(mem, "daily", today.isoformat(), today.isoformat())
        due, _ = compute_due(load_state(mem)[0], today)
        assert all(d["tier"] != "daily" for d in due)
        # 3. 欠账分批：daily=11-20，区间 8 天，只处理前 3 天
        mark(mem, "daily", "2026-11-20", today.isoformat())
        due, _ = compute_due(load_state(mem)[0], today)
        daily = next(d for d in due if d["tier"] == "daily")
        assert daily["batch_end"] == "2026-11-22"
        assert daily["mark_after_run"] == "2026-11-23"
        # 4. 小批不分批：daily=11-26，区间 2 天
        mark(mem, "daily", "2026-11-26", today.isoformat())
        due, _ = compute_due(load_state(mem)[0], today)
        daily = next(d for d in due if d["tier"] == "daily")
        assert daily["batch_end"] is None and daily["mark_after_run"] == today.isoformat()
        # 5. 阈值：monthly 6 天不触发、7 天触发；learnings 3 天触发
        mark(mem, "monthly", "2026-11-22", today.isoformat())
        mark(mem, "learnings", "2026-11-25", today.isoformat())
        due, _ = compute_due(load_state(mem)[0], today)
        names = {d["tier"] for d in due}
        assert "monthly" not in names and "learnings" in names
        mark(mem, "monthly", "2026-11-21", today.isoformat())
        due, _ = compute_due(load_state(mem)[0], today)
        assert "monthly" in {d["tier"] for d in due}
        # 6. 时钟回拨：状态晚于今天不触发（测试夹具直接构造）
        state = load_state(mem)[0]
        state["permanent"] = "2026-12-01"
        atomic_write_json(mem / STATE_NAME, state)
        due, notes = compute_due(load_state(mem)[0], today)
        assert all(d["tier"] != "permanent" for d in due)
        assert any("时钟回拨" in n for n in notes)
        # 7. 合并不丢字段、无临时文件残留
        state = load_state(mem)[0]
        assert state["daily"] == "2026-11-26" and state["learnings"] == "2026-11-25"
        assert not list(mem.glob(STATE_NAME + ".*.tmp"))
        # 8. 损坏状态：拒绝读取与写回
        (mem / STATE_NAME).write_text("{bad json", encoding="utf-8")
        for fn in (lambda: load_state(mem),
                   lambda: mark(mem, "daily", today.isoformat(), today.isoformat())):
            try:
                fn()
                raise AssertionError("损坏状态未被拦截")
            except ValueError:
                pass
        # 9. 非法参数：未知层、非法日期、未来状态日期
        for bad in (lambda: mark(mem, "weekly", today.isoformat(), today.isoformat()),
                    lambda: mark(mem, "daily", "2026-13-99", today.isoformat()),
                    lambda: mark(mem, "daily", "2026-11-29", today.isoformat())):
            try:
                bad()
                raise AssertionError("非法参数未被拦截")
            except ValueError:
                pass
        # 10. memory 目录缺失：读取与写回均拒绝
        absent = mem.parent / "absent"
        for fn in (lambda: load_state(absent),
                   lambda: mark(absent, "daily", today.isoformat(), today.isoformat())):
            try:
                fn()
                raise AssertionError("缺失目录未被拦截")
            except ValueError:
                pass
    print("selftest: 10 组断言全部通过")
    return 0


def main():
    ap = argparse.ArgumentParser(description="三层记忆整理状态工具")
    ap.add_argument("--memory-dir", help="工作区 memory 目录")
    ap.add_argument("--today", help="本次整理日历日 YYYY-MM-DD，默认运行环境本地今天")
    ap.add_argument("--mark", help="写回指定层状态")
    ap.add_argument("--date", help="配合 --mark 的日期 YYYY-MM-DD")
    ap.add_argument("--selftest", action="store_true", help="运行自测")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if not args.memory_dir:
        ap.error("需要 --memory-dir（或使用 --selftest）")
    if args.date and not args.mark:
        ap.error("--date 必须配合 --mark")
    try:
        if args.mark:
            if not args.date:
                ap.error("--mark 需要配合 --date")
            state = mark(args.memory_dir, args.mark, args.date, args.today)
            print(json.dumps({"marked": args.mark, "date": args.date, "state": state}, ensure_ascii=False))
            return 0
        today = parse_date(args.today) if args.today else dt.date.today()
        state, status = load_state(args.memory_dir)
        due, notes = compute_due(state, today)
        print(json.dumps({"today": today.isoformat(), "state_status": status,
                          "due": due, "notes": notes}, ensure_ascii=False, indent=2))
        return 0
    except (ValueError, OSError) as e:
        print(json.dumps({"error": str(e)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
