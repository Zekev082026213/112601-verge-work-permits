"""道路养护作业许可 HTTP 服务。

运行：
    python3 permit_desk.py --port 8766
    python3 permit_desk.py --port 8766 --evidence-url http://127.0.0.1:8765

服务仅使用 Python 标准库。领域规则在 :mod:`permit_core`。
"""

from __future__ import annotations

import argparse
import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from permit_core import DATA, PermitError, PermitStore, read_json

STATIC = Path(__file__).resolve().parent / "static"


class PermitDesk(ThreadingHTTPServer):
    """HTTP server；测试可使用 ``PermitDesk(0)`` 后读取 server.store。"""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        port: int = 8766,
        folder: str | Path = DATA,
        host: str = "127.0.0.1",
        *,
        evidence_url: str | None = None,
        register: dict[str, Any] | None = None,
        now: int | float | None = None,
        bootstrap_messages: bool | None = None,
    ) -> None:
        self.folder = Path(folder)
        loaded_from_folder = register is None
        if register is None:
            register = read_json(self.folder / "register.json")
        messages: list[dict[str, Any]] = []
        messages_path = self.folder / "messages.json"
        if messages_path.exists():
            try:
                messages = read_json(messages_path)
            except Exception:
                messages = []
        if now is None:
            now = max((m.get("received_at", 0) for m in messages), default=0)
        self.store = PermitStore(
            register,
            data_folder=self.folder,
            evidence_url=evidence_url,
            now=now or 0,
        )
        if bootstrap_messages is None:
            bootstrap_messages = loaded_from_folder and messages_path.exists()
        if bootstrap_messages and messages:
            self.store.ingest_messages(messages)
        self.host = host
        super().__init__((host, port), PermitHandler)

    def __setattr__(self, name: str, value: Any) -> None:
        store = self.__dict__.get("store")
        # 让测试/脚本可以直接写 server.now 等领域状态；HTTP server 自身属性仍留在 server。
        if store is not None and name not in {"store", "folder"} and hasattr(store, name):
            setattr(store, name, value)
        else:
            super().__setattr__(name, value)

    def __getattr__(self, name: str) -> Any:
        # 方便调用方直接 server.waiting_for(...) / server.permits。
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self.__dict__["store"], name)


class PermitHandler(BaseHTTPRequestHandler):
    server: PermitDesk

    # ------------------------------------------------------------ responses

    def send_json(self, status: int, data: Any) -> None:
        payload = json.dumps(data, ensure_ascii=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Role, X-Crew, X-County")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, OPTIONS")
        self.end_headers()
        try:
            self.wfile.write(payload)
        except BrokenPipeError:
            pass

    def send_static(self, relative: str) -> None:
        path = (STATIC / relative).resolve()
        if STATIC.resolve() not in path.parents and path != STATIC:
            self.send_json(403, {"status": "forbidden"})
            return
        if not path.is_file():
            self.send_json(404, {"status": "not_found"})
            return
        content = path.read_bytes()
        content_type = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
        }.get(path.suffix, "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def read_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise PermitError("请求体不是有效 JSON", code="bad_json", status=400) from exc
        if not isinstance(data, dict):
            raise PermitError("请求体必须是 JSON 对象", code="bad_json", status=400)
        return data

    def query(self) -> dict[str, Any]:
        parsed = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        return {k: v[-1] for k, v in parsed.items()}

    def log_message(self, fmt: str, *args: Any) -> None:
        return

    # --------------------------------------------------------------- routing

    @staticmethod
    def api_index() -> dict[str, Any]:
        return {
            "service": "road-maintenance-permit-desk",
            "roles": ["county_duty_desk", "crew", "field_control_point"],
            "get": ["/health", "/board", "/waiting", "/impacts", "/duty/handover", "/permits", "/proposals"],
            "post": [
                "/proposals",
                "/proposals/{id}/approvals",
                "/proposals/{id}/reschedule",
                "/permits/{id}/readiness",
                "/permits/{id}/activate",
                "/permits/{id}/enter",
                "/permits/{id}/return",
                "/field/reports",
                "/field/site-checks",
                "/sync/messages",
                "/sync/partner",
                "/shifts/handover",
            ],
        }

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Role, X-Crew, X-County")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, OPTIONS")
        self.end_headers()

    def do_PUT(self) -> None:  # noqa: N802
        self.do_POST()

    def do_PATCH(self) -> None:  # noqa: N802
        self.do_POST()

    def do_GET(self) -> None:  # noqa: N802
        try:
            route = urlsplit(self.path).path
            if route in {"/api", "/api/"}:
                self.send_json(200, self.api_index())
                return
            parts = [unquote(p) for p in route.split("/") if p]
            if parts and parts[0] == "api":
                parts = parts[1:]
            route_key = tuple(parts)
            q = self.query()
            store = self.server.store

            if not parts:
                self.send_static("index.html")
                return
            if parts[0] in {"app.js", "styles.css"} and len(parts) == 1:
                self.send_static(parts[0])
                return
            if parts[0] == "static" and len(parts) == 2:
                self.send_static(parts[1])
                return

            if parts == ["health"]:
                self.send_json(200, {"status": "ok", "service": "permit-desk", "shift": store.shift_number})
            elif parts == ["register"]:
                self.send_json(200, store.register)
            elif parts == ["state"]:
                self.send_json(200, store.snapshot())
            elif parts == ["board"]:
                self.send_json(200, store.board(at=self._qfloat(q, "at")))
            elif parts == ["waiting"]:
                self.send_json(
                    200,
                    store.waiting_for(
                        q.get("permit") or q.get("id") or q.get("ref"),
                        crew=q.get("crew"),
                        at=self._qfloat(q, "at"),
                    ),
                )
            elif route_key in {("impacts",), ("schedule-impact",), ("schedule-impacts",)}:
                self.send_json(
                    200, store.schedule_impact(q.get("village"), at=self._qfloat(q, "at"))
                )
            elif route_key in {("shifts", "current"), ("shift", "current"), ("duty", "current")}:
                self.send_json(200, store.shift_report())
            elif route_key in {("duty", "handover"), ("shift", "handover"), ("desk", "handover")}:
                self.send_json(200, store.shift_report())
            elif parts == ["duty", "reports"] or parts == ["shifts", "reports"]:
                self.send_json(200, {"reports": store.shift_reports})
            elif parts == ["audit"]:
                self.send_json(200, {"audit": store.audit})
            elif parts == ["discrepancies"]:
                self.send_json(200, {"discrepancies": store.discrepancies})
            elif parts == ["field", "inbox"] or parts == ["inbox"]:
                self.send_json(200, {"messages": store.inbox})
            elif parts == ["proposals"]:
                self.send_json(200, {"proposals": list(store.proposals.values())})
            elif len(parts) == 2 and parts[0] == "proposals":
                self.send_json(200, store.get_proposal(parts[1]))
            elif len(parts) == 3 and parts[0] == "proposals" and parts[2] in {"waiting", "plan"}:
                self.send_json(200, store.waiting_for(parts[1], at=self._qfloat(q, "at")))
            elif len(parts) == 3 and parts[0] == "proposals" and parts[2] == "parts":
                self.send_json(200, store.approvable_parts(parts[1]))
            elif parts == ["permits"]:
                self.send_json(200, {"permits": list(store.permits.values())})
            elif len(parts) == 2 and parts[0] == "permits":
                self.send_json(200, store.get_permit(parts[1]))
            elif len(parts) == 3 and parts[0] == "permits" and parts[2] == "waiting":
                self.send_json(200, store.waiting_for(parts[1], at=self._qfloat(q, "at")))
            else:
                self.send_json(404, {"status": "not_found", "path": route})
        except PermitError as exc:
            self.send_json(exc.status, {"status": exc.code, "error": exc.message, **exc.details})
        except Exception as exc:  # pragma: no cover - defensive HTTP boundary
            self.send_json(500, {"status": "internal_error", "error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802, C901
        try:
            route = urlsplit(self.path).path
            parts = [unquote(p) for p in route.split("/") if p]
            if parts and parts[0] == "api":
                parts = parts[1:]
            route_key = tuple(parts)
            data = self.read_body()
            q = self.query()
            store = self.server.store
            if "at" in q and "at" not in data:
                data["at"] = self._qfloat(q, "at")

            # 逻辑时钟。
            if parts == ["clock"]:
                raw_now = data.get("now", data.get("at"))
                if raw_now is None:
                    raise PermitError("clock 需要 now 或 at", code="bad_clock")
                try:
                    store.now = float(raw_now)
                except (TypeError, ValueError) as exc:
                    raise PermitError("clock 必须是数字", code="bad_clock") from exc
                self.send_json(200, {"now": store.now})
                return

            # 无实体前缀的便捷别名。
            if route_key in {("apply",), ("proposals",)}:
                result = store.submit_proposal(data)
                self.send_json(201, result)
                return
            if route_key == ("evaluate",):
                self.send_json(
                    200,
                    store.evaluate(
                        data.get("segments", []),
                        data.get("sites", []),
                        data.get("window"),
                        passage_retained=bool(data.get("passage_retained", False)),
                        at=data.get("at"),
                    ),
                )
                return
            if route_key == ("approvals",):
                pid = data.get("proposal") or data.get("proposal_id") or data.get("id")
                self.send_json(200, store.grant_approval(pid, data))
                return
            if len(parts) == 3 and parts[0] == "proposals" and parts[2] == "approvals":
                self.send_json(200, store.grant_approval(parts[1], data))
                return
            if len(parts) == 3 and parts[0] == "counties" and parts[2] in {"approvals", "approval"}:
                data.setdefault("county", parts[1])
                pid = data.get("proposal") or data.get("proposal_id") or data.get("id")
                self.send_json(200, store.grant_approval(pid, data))
                return

            # 常见 REST 命名别名，降低不同调用方的对接成本。
            if route_key in {("permits", "apply"), ("permit", "apply"), ("permissions", "apply")}:
                self.send_json(201, store.submit_proposal(data))
                return
            if route_key in {("permits", "approve"), ("permit", "approve"), ("county", "approve")}:
                pid = data.get("proposal") or data.get("proposal_id") or data.get("id") or data.get("permit")
                self.send_json(200, store.grant_approval(pid, data))
                return
            if route_key in {("permits", "confirm"), ("permits", "readiness"), ("control", "readiness")}:
                pid = data.get("permit") or data.get("permit_id") or data.get("id")
                self.send_json(200, store.confirm_readiness(pid, data))
                return
            if route_key in {("permits", "activate"), ("credentials", "activate"), ("admission", "activate"), ("receipts", "activate")}:
                pid = data.get("permit") or data.get("permit_id") or data.get("id")
                self.send_json(200, store.activate_admission(pid, data))
                return
            if route_key in {("permits", "enter"), ("permit", "enter"), ("entry",)}:
                pid = data.get("permit") or data.get("permit_id") or data.get("id")
                self.send_json(200, store.enter(pid, data))
                return
            if route_key in {("permits", "return"), ("permit", "return"), ("returns",)}:
                pid = data.get("permit") or data.get("permit_id") or data.get("id")
                self.send_json(200, store.return_segments(pid, data))
                return
            if route_key in {("reschedule",), ("permits", "reschedule"), ("proposals", "reschedule")}:
                pid = data.get("ref") or data.get("permit") or data.get("proposal") or data.get("id")
                self.send_json(200, store.reschedule(pid, data))
                return

            if route_key == ("permits",):
                self.send_json(201, store.create_permit(data))
                return
            if route_key == ("enter",):
                pid = data.get("permit") or data.get("permit_id") or data.get("id")
                self.send_json(200, store.enter(pid, data))
                return
            if route_key == ("return",):
                pid = data.get("permit") or data.get("permit_id") or data.get("id")
                self.send_json(200, store.return_segments(pid, data))
                return

            if len(parts) == 3 and parts[0] == "permits" and parts[2] in {"readiness", "ready", "activate"}:
                if parts[2] == "activate":
                    self.send_json(200, store.activate_admission(parts[1], data))
                else:
                    self.send_json(200, store.confirm_readiness(parts[1], data))
                return
            if len(parts) == 3 and parts[0] == "permits" and parts[2] in {"enter", "entry"}:
                self.send_json(200, store.enter(parts[1], data))
                return
            if len(parts) == 3 and parts[0] == "permits" and parts[2] in {"return", "returns"}:
                self.send_json(200, store.return_segments(parts[1], data))
                return
            if len(parts) == 3 and parts[0] in {"permits", "proposals"} and parts[2] == "reschedule":
                self.send_json(200, store.reschedule(parts[1], data))
                return

            if route_key in {("field", "reports"), ("field", "events"), ("reports",), ("events",)}:
                self.send_json(202, store.receive_report(data))
                return
            if route_key in {("field", "entry"), ("entries",)}:
                data["kind"] = "entry"
                self.send_json(202, store.receive_report(data))
                return
            if route_key in {("field", "clearance"), ("clearances",)}:
                data["kind"] = "clearance"
                self.send_json(202, store.receive_report(data))
                return
            if route_key in {("field", "site-checks"), ("site-checks",), ("sites", "check")}:
                self.send_json(200, store.verify_site(data))
                return
            if route_key in {("village", "window"), ("villages", "window"), ("schedule", "window")}:
                change = store.apply_schedule_change(
                    data.get("village"),
                    data.get("before"),
                    data.get("now") or data.get("window"),
                    at=data.get("at"),
                    source=data.get("source", "api"),
                )
                self.send_json(200, change)
                return

            if route_key in {("sync", "messages"), ("evidence", "messages")}:
                try:
                    size = int(data.get("size", 100))
                    after = data.get("after")
                    if after is not None:
                        after = int(after)
                except (TypeError, ValueError) as exc:
                    raise PermitError("after/size 必须是整数", code="bad_window") from exc
                self.send_json(
                    200,
                    store.sync_messages(
                        after=after,
                        size=size,
                        evidence_url=data.get("evidence_url"),
                    ),
                )
                return
            if route_key in {("sync", "partner"), ("evidence", "partner"), ("reconcile",)}:
                self.send_json(
                    200,
                    store.sync_partner(data.get("desks"), evidence_url=data.get("evidence_url")),
                )
                return
            if route_key in {
                ("shifts", "handover"),
                ("shift", "handover"),
                ("duty", "handover"),
                ("desk", "handover"),
                ("handover",),
            }:
                self.send_json(200, store.handover(data))
                return
            if len(parts) == 3 and parts[0] == "discrepancies" and parts[2] == "resolve":
                for disc in store.discrepancies:
                    if disc.get("id") == parts[1]:
                        disc["resolved"] = True
                        disc["resolution"] = data
                        self.send_json(200, disc)
                        return
                raise PermitError("discrepancy not found", code="not_found", status=404)

            self.send_json(404, {"status": "not_found", "path": route})
        except PermitError as exc:
            self.send_json(exc.status, {"status": exc.code, "error": exc.message, **exc.details})
        except Exception as exc:  # pragma: no cover
            self.send_json(500, {"status": "internal_error", "error": str(exc)})

    @staticmethod
    def _qfloat(q: dict[str, Any], key: str) -> float | None:
        if key not in q or q[key] == "":
            return None
        try:
            return float(q[key])
        except ValueError as exc:
            raise PermitError(f"{key} 必须是数字", code="bad_query", status=400) from exc


PermitService = PermitDesk
WorkPermitService = PermitDesk
app = PermitDesk
application = PermitDesk


def create_server(port: int = 0, folder: str | Path = DATA, **kwargs: Any) -> PermitDesk:
    """创建可由测试或 WSGI/进程管理器托管的 HTTP 服务。"""
    return PermitDesk(port, folder, **kwargs)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8766")))
    parser.add_argument("--data", type=Path, default=DATA)
    parser.add_argument("--evidence-url", default=None, help="evidence_desk.py 地址，例如 http://127.0.0.1:8765")
    args = parser.parse_args()
    server = PermitDesk(args.port, args.data, host=args.host, evidence_url=args.evidence_url)
    print(f"作业许可服务 http://{args.host}:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
