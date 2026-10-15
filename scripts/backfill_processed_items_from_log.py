"""按已核实的任务所有者，从抓取日志补录遗失的图片预筛通过商品。

默认只预览。正式执行必须显式传入 --apply，且数据库已完成结构升级。
"""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
from pathlib import Path
import re
import sys
from uuid import UUID

import psycopg2
from sqlalchemy.engine.url import make_url
from sqlalchemy.exc import SQLAlchemyError


PASS = re.compile(r"^\[(?P<time>\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] \[(?P<task>[^]]+)\].*商品 #(?P<id>\d{1,30}) 图片预筛通过。")
CHECKPOINT = "图片预筛通过，立即逐条写入结果历史。"
FAILURE = ("写入失败", "结果保存失败")


def candidates_from_log(path: Path, task_name: str, start: str, end: str) -> set[str]:
    ids: set[str] = set()
    pending: tuple[str, str] | None = None
    try:
        with path.open("r", encoding="utf-8", errors="replace") as source:
            for line in source:
                match = PASS.match(line)
                if match:
                    pending = (match["time"], match["id"]) if match["task"] == task_name else None
                    continue
                if pending and any(reason in line for reason in FAILURE):
                    pending = None
                    continue
                if pending and CHECKPOINT in line and start <= pending[0] < end:
                    ids.add(pending[1])
                    pending = None
    except OSError as exc:
        raise RuntimeError("无法读取抓取日志") from exc
    return ids


def main() -> int:
    parser = argparse.ArgumentParser(description="从指定时段日志补录已处理商品去重历史")
    parser.add_argument("--log", type=Path, required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--owner-id", required=True)
    parser.add_argument("--start", required=True, help="本地时间 YYYY-MM-DD HH:MM:SS")
    parser.add_argument("--end", required=True, help="本地时间 YYYY-MM-DD HH:MM:SS，不包含")
    parser.add_argument("--item-id", action="append", default=[], help="只补录这个商品 ID，可重复指定")
    parser.add_argument("--all-candidates", action="store_true", help="明确接受指定时段全部候选")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    try:
        task_id = str(UUID(args.task_id))
        owner_id = str(UUID(args.owner_id))
        if not re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", args.start):
            raise ValueError("开始时间格式错误")
        if not re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d", args.end) or args.end <= args.start:
            raise ValueError("结束时间格式错误")
        datetime.fromisoformat(args.start)
        datetime.fromisoformat(args.end)
        from src.config import DATABASE_URL
        url = make_url(DATABASE_URL())
        connection = psycopg2.connect(
            host=url.host, port=url.port, dbname=url.database,
            user=url.username, password=url.password, connect_timeout=5,
        )
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT task_name FROM tasks WHERE id=%s AND owner_id=%s", (task_id, owner_id))
                row = cursor.fetchone()
                if row is None:
                    raise ValueError("任务与所属用户不匹配，拒绝补录")
                task_name = row[0]
                item_ids = candidates_from_log(args.log, task_name, args.start, args.end)
                selected = set(args.item_id)
                if selected and (not all(re.fullmatch(r"\d{1,30}", item_id) for item_id in selected)
                                 or not selected.issubset(item_ids)):
                    raise ValueError("指定商品 ID 不在核实后的日志候选中")
                if selected:
                    item_ids &= selected
                elif args.apply and not args.all_candidates:
                    raise ValueError("批量补录须显式传入 --all-candidates")
                digest = hashlib.sha256(args.log.read_bytes()).hexdigest()
                print(f"任务={task_name} 用户={owner_id} 候选数={len(item_ids)} 日志SHA256={digest}")
                if not args.apply:
                    print("仅预览；未修改数据库。")
                    connection.rollback()
                    return 0
                cursor.execute("SELECT to_regclass('public.processed_items')")
                if cursor.fetchone()[0] is None:
                    raise ValueError("数据库尚未建立独立去重历史表")
                inserted = 0
                for item_id in sorted(item_ids):
                    cursor.execute("""
                        INSERT INTO processed_items (id, owner_id, item_id)
                        VALUES (gen_random_uuid(), %s, %s)
                        ON CONFLICT (owner_id, item_id) DO NOTHING
                    """, (owner_id, item_id))
                    inserted += cursor.rowcount
                cursor.execute("""
                    INSERT INTO audit_logs (id, user_id, action, resource_type, resource_id, details)
                    VALUES (gen_random_uuid(), %s, 'dedup_history_backfilled', 'processed_items', %s,
                            jsonb_build_object('candidate_count', %s, 'inserted_count', %s,
                                               'log_sha256', %s, 'start', %s, 'end', %s))
                """, (owner_id, task_id, len(item_ids), inserted, digest, args.start, args.end))
                connection.commit()
                print(f"已补录 {inserted} 件商品；其他 {len(item_ids)-inserted} 件已在历史中。")
                return 0
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
    except (OSError, RuntimeError, ValueError, psycopg2.Error, SQLAlchemyError) as exc:
        print(f"补录失败：{type(exc).__name__}；数据库未提交本次事务。", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
