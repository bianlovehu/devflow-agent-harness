# 文件用途：供容器检查API就绪、worker实际轮询/租约心跳与数据库依赖；不请求模型。
import argparse
import json
import os
import threading
import time
import uuid
from pathlib import Path
from urllib.request import urlopen

from devflow.core.config import get_settings
from devflow.ops.health import inspect_health
from devflow.storage.database import create_database_engine


def worker_heartbeat():
    filename = os.environ.get("DEVFLOW_WORKER_HEARTBEAT")
    if filename:
        target = Path(filename)
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(
            f"{target.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
        )
        payload = json.dumps({"pid": os.getpid(), "at": time.time()})
        try:
            temporary.write_text(payload, encoding="utf-8", newline="\r\n")
            for attempt in range(3):
                try:
                    temporary.replace(target)
                    return
                except PermissionError:
                    if attempt == 2:
                        raise
                    time.sleep(0.02 * (attempt + 1))
        finally:
            if temporary.exists():
                try:
                    temporary.unlink()
                except OSError:
                    pass


def check_worker(filename, *, maximum_age=15):
    value = json.loads(Path(filename).read_text(encoding="utf-8"))
    if not 0 <= time.time() - value["at"] <= maximum_age:
        return False
    # SIG0仅在POSIX是非破坏性的进程检查；Windows不可用os.kill模拟。
    if os.name == "posix":
        os.kill(value["pid"], 0)
    return True


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("service", choices=["api", "worker"])
    args = parser.parse_args()
    try:
        if args.service == "api":
            with urlopen("http://127.0.0.1:8000/api/v1/health", timeout=5) as response:
                ready = response.status == 200 and json.load(response)["status"] == "ok"
        else:
            ready = check_worker(os.environ["DEVFLOW_WORKER_HEARTBEAT"])
            engine = create_database_engine(get_settings())
            try:
                ready = ready and inspect_health(engine).status == "ok"
            finally:
                engine.dispose()
    except (OSError, ValueError, KeyError):
        ready = False
    raise SystemExit(0 if ready else 1)


if __name__ == "__main__":
    main()
