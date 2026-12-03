"""关闭进程。开关关闭时保持运行，不领取到期记录。"""

import json
import logging
import os
import secrets
import signal
import sys
import threading
import time

from common.atomgit import AtomGit
from common.store import initialize
from issue_gov.closeout.execute import execute_claimed
from issue_gov.closeout.schedule import claim, retry_failed
from issue_gov.settings import Config

LOG = logging.getLogger("issue-gov-close")
IDLE_SECONDS = 30


def run_once(config: Config, client: AtomGit, now: float | None = None) -> bool:
    """领取并处理一条到期记录。开关关闭或没有到期记录时返回 False。"""
    if not config.timeout_close_enabled:
        return False
    current = time.time() if now is None else now
    row = claim(config, current, secrets.token_hex(8))
    if row is None:
        return False
    execute_claimed(config, client, row, current)
    return True


def run_closer(config: Config) -> None:
    """持续处理到期记录，直到收到停止信号。"""
    initialize(config)
    stop = threading.Event()

    def request_stop(signum, frame) -> None:
        LOG.info("收到停止信号，当前关闭结束后退出")
        stop.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)
    threading.Thread(target=_serve_health, args=(stop,), name="issue-gov-close-health", daemon=True).start()
    client = AtomGit(config.token)
    if config.timeout_close_enabled:
        LOG.info("超时关闭已启动：工作日=%s，接入仓库=%s",
                 config.close_after_working_days, ",".join(config.repositories))
    else:
        LOG.info("超时关闭未开启：ISSUE_TIMEOUT_CLOSE_ENABLED=0")
    while not stop.is_set():
        if not config.timeout_close_enabled:
            stop.wait(IDLE_SECONDS)
            continue
        try:
            worked = run_once(config, client)
        except Exception:
            LOG.exception("超时关闭本轮失败，稍后继续")
            stop.wait(IDLE_SECONDS)
            continue
        if not worked:
            stop.wait(IDLE_SECONDS)


def _serve_health(stop: threading.Event) -> None:
    """提供关闭进程存活检查。端口被占用时只记录日志，不阻止关闭。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    port_text = os.environ.get("CLOSE_HEALTH_PORT", "7002").strip() or "7002"
    if not port_text.isascii() or not port_text.isdecimal():
        return
    port = int(port_text)

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args) -> None:
            return

    try:
        server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    except OSError:
        LOG.warning("关闭进程健康检查端口 %s 不可用，跳过", port)
        return
    server.timeout = 1
    while not stop.is_set():
        server.handle_request()
    server.server_close()


def main() -> None:
    """容器入口。--retry-failed 只恢复关闭失败记录，不触碰分析队列。"""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.umask(0o077)
    config = Config.from_file()
    if len(sys.argv) > 1 and sys.argv[1] == "--retry-failed":
        print(json.dumps({"requeued": retry_failed(config)}, ensure_ascii=False))
        return
    if not config.database_url:
        LOG.error("关闭进程只在服务模式运行")
        raise SystemExit(1)
    run_closer(config)
