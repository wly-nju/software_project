"""Loopback-only HTTP adapter for actual request, permission and load verification."""

from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from urllib.parse import parse_qs, urlsplit

from sqlalchemy.exc import SQLAlchemyError

from ticketing.application.booking import BookingItem, BookingRequest
from ticketing.application.context import AccessDenied, ApplicationError
from ticketing.domain.common import DomainError, StateConflict


class LocalServer(ThreadingHTTPServer):
    """The desktop prototype has no public-network or production HTTP deployment mode."""

    daemon_threads = True
    request_queue_size = 128

    def __init__(self, services, port=8765):
        """Init."""
        self.services = services
        super().__init__(("127.0.0.1", port), ApiHandler)


class ApiHandler(BaseHTTPRequestHandler):
    """Responses never include tokens in URLs/logs, SQL errors or credential internals."""

    server: LocalServer

    def log_message(self, _format, *args):  # pylint: disable=arguments-differ
        """Suppress request logging so authentication inputs and ticket tokens are not recorded."""

    def do_GET(self):  # pylint: disable=invalid-name
        """Public browsing and selected authenticated read routes share application services."""
        self.handle_api()

    def do_POST(self):  # pylint: disable=invalid-name
        """Only explicit JSON routes are accepted; no file serving or arbitrary method execution."""
        self.handle_api()

    def body(self):
        """Bound and validate the body before JSON parsing; chunked transfer is unsupported."""
        if self.headers.get_content_type() != "application/json":
            raise ApplicationError("请求须使用application/json。")
        size = int(self.headers.get("Content-Length", "0"))
        if size <= 0 or size > 65_536 or self.headers.get("Transfer-Encoding"):
            raise ApplicationError("JSON请求大小须在1～65536字节之间。")
        payload = json.loads(self.rfile.read(size))
        if not isinstance(payload, dict):
            raise ApplicationError("请求内容须为JSON对象。")
        return payload

    def handle_api(self):
        """Business refusals remain distinguishable from backend failures in performance evidence."""
        try:
            result = self.route()
            code, response = 200, {"ok": True, "data": result}
        except AccessDenied as exc:
            code, response = 403, {"ok": False, "kind": "access_denied", "message": str(exc)}
        except StateConflict as exc:
            code, response = 409, {"ok": False, "kind": "business_rejected", "message": str(exc)}
        except (ApplicationError, DomainError) as exc:
            backend = isinstance(exc.__cause__, SQLAlchemyError)
            code, response = (503 if backend else 400), {
                "ok": False,
                "kind": "backend_failure" if backend else "invalid_request",
                "message": str(exc),
            }
        except (ValueError, KeyError, TypeError):
            code, response = 400, {
                "ok": False,
                "kind": "invalid_request",
                "message": "请求字段或格式不正确。",
            }
        except Exception:  # pylint: disable=broad-exception-caught
            code, response = 500, {
                "ok": False,
                "kind": "backend_failure",
                "message": "服务处理失败。",
            }
        content = json.dumps(response, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(content)
        except (BrokenPipeError, ConnectionResetError):
            pass  # The business result remains persisted when a client disconnects.

    def route(self):
        """An allowlist of adapters provides no access to arbitrary service attributes."""
        services = self.server.services
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip("/")
        filters = {key: values[-1] for key, values in parse_qs(parsed.query).items()}
        authorization = self.headers.get("Authorization", "")
        token = authorization[7:] if authorization.startswith("Bearer ") else ""
        if self.command == "GET":
            if path == "/api/events":
                return services.search.query(filters)
            if path.startswith("/api/events/"):
                return services.search.detail(path.rsplit("/", 1)[1])
            if path == "/api/orders":
                return services.booking.list_orders(token)
            if path.startswith("/api/orders/"):
                return services.booking.order_detail(token, path.rsplit("/", 1)[1])
            readers = {
                "/api/tickets": services.booking.held_tickets,
                "/api/waitlist": services.waitlist.list,
                "/api/transfers": services.transfers.list,
                "/api/messages": services.notifications.messages,
                "/api/refunds": services.refunds.list,
                "/api/checker/sessions": services.checkins.sessions,
                "/api/statistics": services.reports.statistics,
            }
            if path in readers:
                return readers[path](token)
        elif self.command == "POST":
            body = self.body()
            if path == "/api/login":
                login = services.auth.login(body["username"], body["password"])
                return {
                    "token": login.token,
                    "username": login.user.username,
                    "user_id": str(login.user.id),
                }
            if path == "/api/register":
                return services.auth.register(body["username"], body["password"])
            if path == "/api/logout":
                return services.auth.logout(token)
            if path == "/api/orders":
                request = BookingRequest(
                    body["request_id"],
                    body["session_id"],
                    tuple(
                        BookingItem(
                            row["identity_key"],
                            row["ticket_type_id"],
                            Decimal(str(row["expected_price"])),
                            row.get("seat_id"),
                        )
                        for row in body["items"]
                    ),
                )
                return {"order_id": services.booking.create_order(token, request)}
            if path == "/api/checkins":
                return services.checkins.scan(token, body["session_id"], body["credential"])
        raise ApplicationError("接口不存在或请求方法不匹配。")
