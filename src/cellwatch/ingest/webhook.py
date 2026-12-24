"""Optional webhook for new alerts. Best effort: it never delays or fails ingestion.

A manager chooses the URL and the server calls it, so it must not reach internal addresses. The
name is resolved once and the connection goes to exactly that checked address, which also
defeats a DNS answer that changes between check and use. Redirects are not followed.
"""

import http.client
import ipaddress
import json
import logging
import queue
import socket
import ssl
import threading
from typing import Any
from urllib.parse import urlsplit

from cellwatch.logs import log

logger = logging.getLogger("ingest.webhook")
TIMEOUT_S = 5.0


class WebhookError(ValueError):
    pass


def parse_url(url: str) -> tuple[str, int, str]:
    """Host, port and path of an acceptable URL."""
    try:
        parts = urlsplit(url)
        port = parts.port or 443
    except ValueError as error:
        raise WebhookError("the URL is not valid") from error
    if parts.scheme != "https" or not parts.hostname:
        raise WebhookError("the URL must start with https://")
    if parts.username or parts.password:
        raise WebhookError("the URL must not contain a login")
    return parts.hostname, port, (parts.path or "/") + (f"?{parts.query}" if parts.query else "")


def resolve_public(host: str, port: int) -> str:
    """One address of the host, after checking that every address is public."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError) as error:
        raise WebhookError("the host name cannot be resolved") from error
    addresses = [str(info[4][0]) for info in infos]
    for address in addresses:
        ip = ipaddress.ip_address(address.partition("%")[0])
        mapped = getattr(ip, "ipv4_mapped", None)
        if not (mapped or ip).is_global or ip.is_multicast:
            raise WebhookError("the host must have public addresses only")
    return addresses[0]


class _PinnedConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, port: int, address: str) -> None:
        self._tls = ssl.create_default_context()
        super().__init__(host, port, timeout=TIMEOUT_S, context=self._tls)
        self._address = address

    def connect(self) -> None:
        raw = socket.create_connection((self._address, self.port), TIMEOUT_S)
        # The certificate is still checked against the name, not the address.
        self.sock = self._tls.wrap_socket(raw, server_hostname=self.host)


def send(url: str, body: dict[str, Any]) -> int:
    host, port, path = parse_url(url)
    connection = _PinnedConnection(host, port, resolve_public(host, port))
    try:
        connection.request(
            "POST", path, json.dumps(body, default=str), {"Content-Type": "application/json"}
        )
        return connection.getresponse().status
    finally:
        connection.close()


class WebhookSender:
    def __init__(self) -> None:
        self._queue: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=1000)
        threading.Thread(target=self._run, name="webhook", daemon=True).start()

    def enqueue(self, url: str, body: dict[str, Any]) -> None:
        try:
            self._queue.put_nowait((url, body))
        except queue.Full:
            log(logger, logging.WARNING, "webhook_queue_full", alert=body.get("alert_id"))

    def _run(self) -> None:
        while True:
            url, body = self._queue.get()
            try:
                status = send(url, body)
                log(logger, logging.INFO, "webhook_sent", alert=body["alert_id"], status=status)
            except Exception as error:
                log(logger, logging.WARNING, "webhook_failed",
                    alert=body.get("alert_id"), error=str(error))  # fmt: skip
