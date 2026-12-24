"""Entry point of the edge agent: ``cellwatch-agent run`` and ``cellwatch-agent status``."""

import argparse
import logging
import signal
import sys
import threading
from collections.abc import Callable
from pathlib import Path

from cellwatch.agent.config import AgentConfig, ConfigError, load_config
from cellwatch.agent.health import HealthMonitor, format_status
from cellwatch.agent.outbox import Outbox
from cellwatch.agent.reader import CanReader, FrameWriter
from cellwatch.agent.uploader import Uploader
from cellwatch.logs import log, setup_logging

logger = logging.getLogger("agent")


def run(config: AgentConfig, stop: threading.Event) -> int:
    outbox = Outbox(config.buffer.path, config.buffer.max_bytes)
    reader = CanReader(config.can.channel, stop)
    writer = FrameWriter(reader, outbox, stop)
    health = HealthMonitor(reader, outbox, config.status_path)
    uploader = Uploader(config, outbox, health, stop)
    crashed: list[str] = []

    def guarded(name: str, target: Callable[[], None]) -> None:
        # A dead thread in a live process would be a silent failure. Stop, and let systemd restart.
        try:
            target()
        except Exception:
            logger.exception("thread_crashed", extra={"fields": {"thread": name}})
            crashed.append(name)
            stop.set()

    threads = [
        threading.Thread(target=guarded, args=(name, target), name=name)
        for name, target in (
            ("reader", reader.run), ("writer", writer.run), ("uploader", uploader.run),
        )
    ]  # fmt: skip
    log(logger, logging.INFO, "started", device=config.mqtt.device_id,
        channel=config.can.channel, stream_id=str(outbox.stream_id))  # fmt: skip
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    outbox.close()
    log(logger, logging.INFO, "stopped")
    return 1 if crashed else 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="cellwatch-agent", description=__doc__)
    parser.add_argument("--config", type=Path, help="default: /etc/cellwatch/agent.toml")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("run", help="record and upload (default service command)")
    commands.add_parser("status", help="print local health")
    commands.add_parser("check-config", help="validate the configuration and exit")
    args = parser.parse_args()
    try:
        config = load_config(args.config)
    except ConfigError as error:
        sys.exit(f"configuration error: {error}")
    if args.command == "status":
        text, alive = format_status(config.status_path)
        print(text)
        sys.exit(0 if alive else 1)
    if args.command == "check-config":
        print("configuration ok")
        return
    setup_logging(config.log_level)
    stop = threading.Event()
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, lambda *_: stop.set())
    sys.exit(run(config, stop))


if __name__ == "__main__":
    main()
