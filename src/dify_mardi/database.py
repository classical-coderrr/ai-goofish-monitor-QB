"""启动已配置的本机 PostgreSQL；绝不初始化或替换数据目录。"""

from __future__ import annotations

import os
import socket
import subprocess
from pathlib import Path

from sqlalchemy.engine import make_url

from .common import PROJECT, load_settings, logger
from .source import Source


def ensure_database():
    source = Source(load_settings()["owner_id"])
    try:
        url = make_url(source.values["DATABASE_URL"])
        with socket.socket() as probe:
            probe.settimeout(2)
            listening = probe.connect_ex((url.host or "127.0.0.1", url.port or 5432)) == 0
        if listening:
            source.task()
            return
        if url.host not in {"127.0.0.1", "localhost", "::1"}:
            raise RuntimeError("商品数据库未就绪，请先启动配置中的数据库服务")
        configured = source.values.get("POSTGRES_DATA_DIR")
        data = Path(configured) if configured else Path(os.environ["LOCALAPPDATA"]) / "ai-goofish-monitor-QB/postgresql/17/data"
        if not data.is_absolute() or not data.is_dir() or (data / "PG_VERSION").read_text(encoding="ascii").strip() != "17":
            raise RuntimeError("找不到已配置的 PostgreSQL 17 数据目录，未初始化或替换任何数据")
        control = PROJECT / ".tmp/dependencies/portable-pg/postgresql-17.11-3-windows-x64/bin/pg_ctl.exe"
        if not control.is_file():
            raise RuntimeError("缺少项目既有 PostgreSQL 运行环境，请先启动商品数据库")
        options = {"capture_output": True, "timeout": 70, "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
        status = subprocess.run([str(control), "status", "-D", str(data)], **options)
        if status.returncode != 3:
            raise RuntimeError("数据库已运行或状态无法确认，请检查连接配置；未更改数据")
        port = url.port or 5432
        with socket.socket() as probe:
            probe.settimeout(2)
            if probe.connect_ex(("127.0.0.1", port)) == 0:
                raise RuntimeError("商品数据库端口已被其他服务占用，未启动新实例")
        log_root = Path(os.environ["LOCALAPPDATA"]) / "Dify/logs"
        log_root.mkdir(parents=True, exist_ok=True)
        # PostgreSQL 是常驻子进程，不能继承 communicate 的输出管道。
        result = subprocess.run([str(control), "start", "-D", str(data), "-w", "-t", "60",
            "-o", f"-h 127.0.0.1 -p {port}", "-l", str(log_root / "mardi-postgres.log")],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=70,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise RuntimeError("商品数据库启动失败，请查看 Dify/logs/mardi-postgres.log")
        source.task()
    except Exception:
        logger.exception("Mardi 商品数据库启动检查失败")
        raise
    finally:
        source.engine.dispose()


if __name__ == "__main__":
    import sys
    sys.stdout.reconfigure(encoding="utf-8")
    ensure_database()
    print("商品数据库已就绪。")
