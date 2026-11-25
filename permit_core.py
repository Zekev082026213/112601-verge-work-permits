"""县区值班台、班组和现场管控点共用的作业许可领域核心。

本模块不依赖 HTTP，既可以嵌入服务，也可以直接在测试或脚本中调用。
时间均为同一作业日内的整数分钟，区间按半开区间 ``[start, end)`` 处理。
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from threading import RLock
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import urlopen
import json


DATA = Path(__file__).resolve().parent / "data"

# 现场/许可状态的中文展示，API 同时保留稳定的英文 code。
STATUS_ZH = {
    "submitted": "已提交，待核定",
    "tentative": "仅有临时意向",
    "issued": "已发证，待进场",
    "ready": "现场已确认进场条件",
    "in_progress": "施工/占用中",
    "partially_returned": "部分路段已交还",
    "awaiting_site_verification": "路段已交还，辅助点待实地核对",
    "completed": "全部路段和辅助点已交还",
    "rejected": "不予准许",
    "revoked": "许可已撤销",
    "approved": "已准许，尚未开工",
    "entered": "已进场",
    "clearance_reported": "已上报清场，待核对",
    "cleared": "实地确认已清出通路",
    "returned": "已交还",
    "reserved": "占用预留中",
    "in_use": "辅助点使用中",
    "pending_verification": "释放前待实地核对",
    "released": "已释放",
    "available": "可用",
}


class PermitError(Exception):
    """可转换为 HTTP 响应的业务错误。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "bad_request",
        status: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.status = status
        self.details = details or {}


def read_json(path: str | Path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return deepcopy(value)
    return [value]


def pick(data: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in data and data[key] is not None:
            return data[key]
    return default


def overlap_span(a: Iterable[float | None], b: Iterable[float | None]) -> list[float | None] | None:
    a0, a1 = a
    b0, b1 = b
    start = max(a0, b0)
    # None 表示尚未交还/释放的开放占用端。
    if a1 is not None and start >= a1:
        return None
    if b1 is not None and start >= b1:
        return None
    ends = [x for x in (a1, b1) if x is not None]
    end: float | None = min(ends) if ends else None
    if end is not None and start >= end:
        return None
    return [start, end]


def point_in_interval(at: float, interval: Iterable[float]) -> bool:
    start, end = interval
    return start <= at < end


def max_simultaneous(intervals: list[dict[str, Any]]) -> int:
    """计算半开区间的最大重叠数。"""
    events: list[tuple[float, int]] = []
    for item in intervals:
        start, end = item["interval"]
        events.append((start, 1))
        events.append((end, -1))
    # 同一时刻先结束再开始，符合半开区间语义。
    events.sort(key=lambda x: (x[0], x[1]))
    current = best = 0
    for _, delta in events:
        current += delta
        best = max(best, current)
    return best


class PermitStore:
    """线程安全的许可状态、冲突规则和交班记录。"""

    def __init__(
        self,
        register: dict[str, Any] | None = None,
        *,
        data_folder: str | Path | None = DATA,
        evidence_url: str | None = None,
        now: int | float = 0,
    ) -> None:
        self.lock = RLock()
        self.data_folder = Path(data_folder) if data_folder else None
        self.evidence_url = evidence_url.rstrip("/") if evidence_url else None
        self.now = now

        if register is None and self.data_folder is not None:
            register = read_json(self.data_folder / "register.json")
        if not isinstance(register, dict):
            raise ValueError("register 必须是对象")
        self.register = deepcopy(register)

        self.segments: dict[str, dict[str, Any]] = deepcopy(register.get("segments", {}))
        self.sites: dict[str, dict[str, Any]] = deepcopy(register.get("shared_sites", {}))
        self.village_windows: dict[str, list[list[float]]] = deepcopy(
            register.get("through_windows", {})
        )

        self.proposals: dict[str, dict[str, Any]] = {}
        for row in register.get("proposals", []):
            proposal = self._normalize_proposal(row)
            self.proposals[proposal["id"]] = proposal

        self.permits: dict[str, dict[str, Any]] = {}
        self.credentials: dict[str, dict[str, Any]] = {}
        self.audit: list[dict[str, Any]] = []
        self.inbox: list[dict[str, Any]] = []
        self.observations: list[dict[str, Any]] = []
        self.discrepancies: list[dict[str, Any]] = []
        self.schedule_changes: list[dict[str, Any]] = []
        self.shift_reports: list[dict[str, Any]] = []
        self.processed_messages: set[int] = set()
        self.seen_event_results: dict[str, dict[str, Any]] = {}
        self.message_cursor = 0
        self.evidence_status: dict[str, Any] = {}
        self.local_transient_seen: set[str] = set()
        self._sequence = 0

        self.shift_number = 1
        self.shift = self._new_shift(1, started_at=0)

        for row in register.get("active_permits", []):
            self._seed_permit(row)

    # ------------------------------------------------------------------ basics

    def _new_shift(self, number: int, *, started_at: float) -> dict[str, Any]:
        return {
            "number": number,
            "started_at": started_at,
            "status": "on_duty",
            "commitments": [],
            "actions": [],
        }

    def _next_id(self, prefix: str) -> str:
        self._sequence += 1
        return f"{prefix}-{self._sequence}"

    def _audit(self, action: str, **payload: Any) -> dict[str, Any]:
        row = {
            "at": payload.pop("at", self.now),
            "shift": self.shift_number,
            "action": action,
            **deepcopy(payload),
        }
        self.audit.append(row)
        self.shift.setdefault("actions", []).append(
            {"at": row["at"], "action": action, "id": payload.get("id") or payload.get("permit")}
        )
        return row

    def _commit(self, commitment: dict[str, Any]) -> None:
        commitment = deepcopy(commitment)
        commitment.setdefault("shift", self.shift_number)
        commitment.setdefault("at", self.now)
        self.shift["commitments"].append(commitment)

    def _normalize_proposal(self, row: dict[str, Any]) -> dict[str, Any]:
        pid = pick(row, "id", "request", "proposal_id")
        if not pid:
            raise ValueError("提案缺少 id")
        return {
            "id": pid,
            "crew": pick(row, "crew", "team", default="unknown-crew"),
            "segments": as_list(pick(row, "segments", "segment", default=[])),
            "sites": as_list(pick(row, "sites", "site", "auxiliary_sites", default=[])),
            "window": list(pick(row, "window", "time_window", default=[0, 0])),
            "note": row.get("note", ""),
            "status": row.get("status", "submitted"),
            "approvals": deepcopy(row.get("approvals", [])),
            "external_hints": deepcopy(row.get("external_hints", [])),
        }

    def _new_admission(self, permit_id: str, epoch: int) -> dict[str, Any]:
        return {
            "epoch": epoch,
            "current": True,
            "credential_id": f"cred-{permit_id}-e{epoch}",
            "token": f"token-{permit_id}-e{epoch}",
            "status": "issued",
            "issued_at": self.now,
            "readiness": None,
        }

    def _seed_permit(self, row: dict[str, Any]) -> dict[str, Any]:
        pid = pick(row, "ref", "id", "permit", "permit_id")
        if not pid:
            raise ValueError("active_permit 缺少 ref/id")
        proposal = self.proposals.get(pid, {})
        segments = as_list(pick(row, "segments", "segment", default=proposal.get("segments", [])))
        sites = as_list(pick(row, "sites", "site", default=proposal.get("sites", [])))
        window = list(pick(row, "window", "time_window", default=proposal.get("window", [0, 0])))
        approved_by = as_list(pick(row, "approved_by", "counties", default=[]))

        permit = {
            "id": pid,
            "proposal_id": row.get("request", pid if pid in self.proposals else None),
            "crew": pick(row, "crew", default=proposal.get("crew", "unknown-crew")),
            "segments": segments,
            "sites": sites,
            "window": window,
            "approved_by": approved_by,
            "approvals": deepcopy(row.get("approvals", [])),
            "status": row.get("status", "issued"),
            "source": row.get("source", "register"),
            "segment_states": {
                seg: {
                    "state": "approved",
                    "physical_state": "unknown",
                    "state_zh": STATUS_ZH["approved"],
                }
                for seg in segments
            },
            "site_claims": {
                site: {
                    "state": "reserved",
                    "state_zh": STATUS_ZH["reserved"],
                    "capacity": self.sites.get(site, {}).get("capacity", 1),
                }
                for site in sites
            },
            "site_verifications": [],
            "admission": self._new_admission(pid, 1),
            "admission_history": [],
            "created_at": row.get("created_at", self.now),
        }
        self.permits[pid] = permit
        self.credentials[permit["admission"]["credential_id"]] = {
            "permit": pid,
            "epoch": 1,
            "current": True,
        }
        self._commit(
            {
                "type": "occupancy_permit_in_register",
                "permit": pid,
                "crew": permit["crew"],
                "segments": segments,
                "sites": sites,
                "window": window,
                "approved_by": approved_by,
            }
        )
        return permit

    def at_time(self, at: float | None) -> float:
        return self.now if at is None else at

    def get_permit(self, permit_id: str | None) -> dict[str, Any]:
        if not permit_id:
            raise PermitError("缺少许可编号", code="permit_required", status=404)
        permit = self.permits.get(permit_id)
        if permit is None:
            raise PermitError(
                f"找不到许可 {permit_id}",
                code="permit_not_found",
                status=404,
                details={"permit": permit_id},
            )
        return permit

    def get_proposal(self, proposal_id: str | None) -> dict[str, Any]:
        if not proposal_id or proposal_id not in self.proposals:
            raise PermitError(
                f"找不到申请 {proposal_id}",
                code="proposal_not_found",
                status=404,
                details={"proposal": proposal_id},
            )
        return self.proposals[proposal_id]

    def window_for_segment(self, permit: dict[str, Any], segment: str) -> list[float]:
        return permit.get("segment_windows", {}).get(segment, permit["window"])

    # ------------------------------------------------------------- geography

    def county_for_segment(self, segment: str) -> str | None:
        return self.segments.get(segment, {}).get("manager")

    def village_for_segment(self, segment: str) -> str | None:
        return self.segments.get(segment, {}).get("village")

    def counties_for_segments(self, segments: list[str]) -> list[str]:
        return sorted({c for s in segments if (c := self.county_for_segment(s))})

    def linked_segments_for_site(self, site: str) -> list[str]:
        row = self.sites.get(site, {})
        used = as_list(row.get("used_by", []))
        if used:
            return used
        # 若台账未列关联路段，则从当前许可/申请中推断。
        linked = set()
        for permit in self.permits.values():
            if site in permit.get("sites", []):
                linked.update(permit.get("segments", []))
        return sorted(linked)

    def counties_for_site(self, site: str) -> list[str]:
        return self.counties_for_segments(self.linked_segments_for_site(site))

    def _validate_scope_ids(self, segments: list[str], sites: list[str]) -> None:
        unknown_segments = [s for s in segments if s not in self.segments]
        unknown_sites = [s for s in sites if s not in self.sites]
        if unknown_segments or unknown_sites:
            raise PermitError(
                "台账中存在未知路段或辅助点",
                code="unknown_register_id",
                status=422,
                details={"unknown_segments": unknown_segments, "unknown_sites": unknown_sites},
            )

    # ------------------------------------------------------------ conflicts

    def _segment_occupancies(
        self, exclude_permit: str | None = None, *, actual_holds: bool = True
    ) -> list[dict[str, Any]]:
        result = []
        for pid, permit in self.permits.items():
            if pid == exclude_permit or permit["status"] in {"rejected", "revoked"}:
                continue
            default_start, default_end = permit["window"]
            for segment, state in permit["segment_states"].items():
                start, scheduled_end = permit.get("segment_windows", {}).get(
                    segment, [default_start, default_end]
                )
                returned_end = (
                    state.get("returned_at")
                    if state.get("state") == "returned"
                    and state.get("returned_at") is not None
                    else None
                )
                if returned_end is not None:
                    end = returned_end
                elif actual_holds:
                    # 未逐段交还前，即使超过计划窗口也仍是开放占用，不能假定已腾出。
                    end = None
                else:
                    # 规划/审批时按计划窗口判断，另以 warning 提示仍须实际交还。
                    end = scheduled_end
                if end is not None and end <= start:
                    continue
                result.append(
                    {
                        "kind": "segment",
                        "id": segment,
                        "interval": [start, end],
                        "scheduled_end": scheduled_end,
                        "open_until_return": end is None,
                        "actual_release_required": returned_end is None,
                        "permit": pid,
                        "crew": permit["crew"],
                        "state": state.get("state"),
                    }
                )
        return result

    def _site_occupancies(
        self, exclude_permit: str | None = None, *, actual_holds: bool = True
    ) -> list[dict[str, Any]]:
        result = []
        for pid, permit in self.permits.items():
            if pid == exclude_permit or permit["status"] in {"rejected", "revoked"}:
                continue
            start, scheduled_end = permit["window"]
            for site, claim in permit.get("site_claims", {}).items():
                released_end = (
                    claim["released_at"]
                    if claim.get("state") == "released" and claim.get("released_at") is not None
                    else None
                )
                if released_end is not None:
                    end = released_end
                elif actual_holds:
                    # 共用辅助点必须完成依赖工序并实地核对后才关闭占用端。
                    end = None
                else:
                    end = scheduled_end
                if end is not None and end <= start:
                    continue
                active_segments = self._dependent_segments_for_claim(permit, site)
                result.append(
                    {
                        "kind": "site",
                        "id": site,
                        "interval": [start, end],
                        "scheduled_end": scheduled_end,
                        "open_until_release": end is None,
                        "actual_release_required": released_end is None,
                        "permit": pid,
                        "crew": permit["crew"],
                        "state": claim.get("state"),
                        "active_segments": active_segments,
                        "capacity": claim.get("capacity", 1),
                        "approved_by": permit.get("approved_by", []),
                        "cross_county": len(self.counties_for_site(site)) > 1,
                        "commitment_note_zh": (
                            "跨县辅助点：必须守住另一县已作出的占用和通行承诺"
                            if len(self.counties_for_site(site)) > 1
                            else ""
                        ),
                    }
                )
        return result

    def _dependent_segments_for_claim(
        self, permit: dict[str, Any], site: str
    ) -> list[str]:
        linked = set(self.linked_segments_for_site(site))
        candidates = [s for s in permit["segments"] if not linked or s in linked]
        if not candidates:
            candidates = list(permit["segments"])
        return [
            s
            for s in candidates
            if permit["segment_states"].get(s, {}).get("state") != "returned"
        ]

    def evaluate(
        self,
        segments: list[str] | str,
        sites: list[str] | str | None = None,
        window: list[float] | tuple[float, float] | None = None,
        *,
        exclude_permit: str | None = None,
        passage_retained: bool = False,
        actual_holds: bool = False,
        at: float | None = None,
    ) -> dict[str, Any]:
        """评估路段、辅助点、通行窗口和既有占用冲突。"""
        segments = as_list(segments)
        sites = as_list(sites)
        window = list(window or [self.at_time(at), self.at_time(at) + 1])
        if len(window) != 2 or window[0] >= window[1]:
            raise PermitError("时段必须是 [start, end) 且 start < end", code="bad_window")
        self._validate_scope_ids(segments, sites)

        blockers: list[dict[str, Any]] = []
        warnings: list[dict[str, Any]] = []
        segment_reports = []

        # 路段独占冲突。
        for segment in segments:
            county = self.county_for_segment(segment)
            village = self.village_for_segment(segment)
            conflicts = []
            for occupancy in self._segment_occupancies(exclude_permit, actual_holds=actual_holds):
                if occupancy["id"] != segment:
                    continue
                hit = overlap_span(window, occupancy["interval"])
                if hit:
                    conflicts.append({**occupancy, "overlap": hit})
            if conflicts:
                blockers.append(
                    {
                        "code": "segment_conflict",
                        "segment": segment,
                        "county": county,
                        "message_zh": f"路段 {segment} 在该时段已被其他许可占用",
                        "conflicts": conflicts,
                    }
                )
            segment_reports.append(
                {"segment": segment, "county": county, "village": village, "conflicts": conflicts}
            )

        # 辅助点容量冲突。
        site_reports = []
        for site in sites:
            capacity = self.sites.get(site, {}).get("capacity", 1)
            overlapping = []
            for occupancy in self._site_occupancies(exclude_permit, actual_holds=actual_holds):
                if occupancy["id"] != site:
                    continue
                hit = overlap_span(window, occupancy["interval"])
                if hit:
                    overlapping.append({**occupancy, "overlap": hit})
            # 若已有占用数达到容量，新申请不能再加入。
            if len(overlapping) >= capacity:
                earliest = 0
                open_ended = False
                for item in overlapping:
                    end = item["interval"][1]
                    if end is None:
                        open_ended = True
                    else:
                        earliest = max(earliest, end)
                if open_ended:
                    earliest = None
                blockers.append(
                    {
                        "code": "shared_site_conflict",
                        "site": site,
                        "capacity": capacity,
                        "release_required": open_ended,
                        "message_zh": (
                            f"辅助点 {site} 尚未完成交还/实地核对，不能假定已释放"
                            if open_ended
                            else f"辅助点 {site} 容量为 {capacity}，所选时段已被占用"
                        ),
                        "held_by": overlapping,
                        "earliest_available_at": earliest,
                    }
                )
            site_reports.append(
                {
                    "site": site,
                    "capacity": capacity,
                    "linked_counties": self.counties_for_site(site),
                    "overlapping": overlapping,
                }
            )

        # 村里定时通行冲突。若县核定可以保留通行，则保留为条件而非阻断。
        passage_reports = []
        village_ids = {self.village_for_segment(s) for s in segments}
        for site in sites:
            for seg in self.linked_segments_for_site(site):
                village_ids.add(self.village_for_segment(seg))
        for village in sorted(v for v in village_ids if v):
            for passage_window in self.village_windows.get(village, []):
                hit = overlap_span(window, passage_window)
                if not hit:
                    continue
                report = {
                    "village": village,
                    "passage_window": passage_window,
                    "overlap": hit,
                    "passage_retained": passage_retained,
                }
                passage_reports.append(report)
                if passage_retained:
                    warnings.append(
                        {
                            "code": "must_keep_passage_open",
                            "village": village,
                            "window": passage_window,
                            "message_zh": f"县已核定可保留 {village} 通行；重叠时段必须让出通路",
                        }
                    )
                else:
                    blockers.append(
                        {
                            "code": "village_passage_conflict",
                            "village": village,
                            "passage_window": passage_window,
                            "overlap": hit,
                            "message_zh": f"{village} 定时通行窗口 {passage_window} 内须保留通行",
                        }
                    )

        return {
            "ok": not blockers,
            "window": window,
            "segments": segment_reports,
            "sites": site_reports,
            "passage": passage_reports,
            "required_counties": self.counties_for_segments(segments),
            "blockers": blockers,
            "warnings": warnings,
        }

    # ------------------------------------------------------------- proposals

    def submit_proposal(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            proposal = self._normalize_proposal(data)
            if proposal["id"] in self.proposals:
                raise PermitError(
                    f"申请 {proposal['id']} 已存在", code="proposal_exists", status=409
                )
            if len(proposal["window"]) != 2:
                raise PermitError("window 必须是 [start, end]", code="bad_window")
            self._validate_scope_ids(proposal["segments"], proposal["sites"])
            evaluation = self.evaluate(
                proposal["segments"], proposal["sites"], proposal["window"]
            )
            proposal["evaluation"] = evaluation
            self.proposals[proposal["id"]] = proposal
            self._audit("proposal_submitted", id=proposal["id"], crew=proposal["crew"])
            return {"proposal": proposal, "evaluation": evaluation}

    def approvable_parts(self, proposal_id: str) -> dict[str, Any]:
        with self.lock:
            proposal = self.get_proposal(proposal_id)
            parts = []
            for segment in proposal["segments"]:
                evaluation = self.evaluate(
                    [segment], proposal["sites"], proposal["window"]
                )
                parts.append(
                    {
                        "segment": segment,
                        "county": self.county_for_segment(segment),
                        "approvable_now": evaluation["ok"],
                        "blockers": evaluation["blockers"],
                    }
                )
            return {"proposal": proposal_id, "parts": parts}

    def record_tentative_approval(
        self,
        proposal_id: str,
        county: str,
        *,
        site: str | None = None,
        at: float | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            proposal = self.get_proposal(proposal_id)
            row = {
                "status": "tentative",
                "county": county,
                "site": site,
                "at": self.at_time(at),
                "source": source,
            }
            proposal["external_hints"].append(row)
            self._audit("tentative_approval_recorded", id=proposal_id, **row)
            return row

    def grant_approval(
        self, proposal_id: str, data: dict[str, Any] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        with self.lock:
            data = {**(data or {}), **kwargs}
            proposal = self.get_proposal(proposal_id)
            county = pick(data, "county", "manager", "by_county")
            if not county:
                raise PermitError("缺少核定县 county", code="county_required")
            decision = pick(data, "decision", "status", default="approve")
            at = self.at_time(pick(data, "at", "time"))
            by = pick(data, "by", "approver", default=f"{county}-desk")

            requested_segments = as_list(
                pick(data, "segments", "segment", default=None)
            )
            if not requested_segments:
                # 一县默认只核定它管辖的路段，不替另一县作决定。
                requested_segments = [
                    s
                    for s in proposal["segments"]
                    if self.county_for_segment(s) == county
                ]
            illegal = [
                s for s in requested_segments if self.county_for_segment(s) != county
            ]
            if illegal:
                raise PermitError(
                    f"{county} 不能核定外县路段 {illegal}",
                    code="jurisdiction_violation",
                    status=403,
                    details={"illegal_segments": illegal},
                )

            sites = as_list(pick(data, "sites", "site", default=proposal["sites"]))
            window = list(pick(data, "window", default=proposal["window"]))
            passage_retained = bool(
                pick(data, "can_keep_passage", "passage_retained", "retains_passage", default=False)
            )

            approval = {
                "county": county,
                "decision": decision,
                "by": by,
                "at": at,
                "segments": requested_segments,
                "sites": sites,
                "window": window,
                "passage_retained": passage_retained,
                "note": data.get("note", ""),
            }

            if decision != "approve":
                proposal["approvals"].append(approval)
                if decision in {"reject", "rejected"}:
                    proposal["status"] = "rejected"
                self._audit("approval_recorded", id=proposal_id, approval=approval)
                return {"proposal": proposal, "permit": self.permits.get(proposal_id)}

            evaluation = self.evaluate(
                requested_segments,
                sites,
                window,
                exclude_permit=proposal_id if proposal_id in self.permits else None,
                passage_retained=passage_retained,
                at=at,
            )
            hard_blockers = [b for b in evaluation["blockers"]]
            if hard_blockers and not data.get("force"):
                raise PermitError(
                    "核定范围仍有冲突，可先准许无冲突部分",
                    code="approval_conflict",
                    status=409,
                    details=evaluation,
                )

            # 冲突核定不能留下“已同意”记录；通过校验后才落账。
            proposal["approvals"].append(approval)
            self._commit(
                {
                    "type": "county_approval_given",
                    "proposal": proposal_id,
                    "county": county,
                    "segments": requested_segments,
                    "sites": sites,
                    "window": window,
                    "passage_retained": passage_retained,
                }
            )
            self._audit("county_approval_given", id=proposal_id, approval=approval)
            permit = self._issue_or_update_permit(proposal, at=at)
            return {"proposal": proposal, "permit": permit, "evaluation": evaluation}

    def _issue_or_update_permit(
        self, proposal: dict[str, Any], *, at: float
    ) -> dict[str, Any] | None:
        pid = proposal["id"]
        approved_segments: list[str] = []
        county_windows: dict[str, list[float]] = {}
        passage_retained = False
        for segment in proposal["segments"]:
            county = self.county_for_segment(segment)
            matching = [
                a
                for a in proposal["approvals"]
                if a.get("decision") == "approve"
                and a.get("county") == county
                and segment in a.get("segments", [])
            ]
            if matching:
                approved_segments.append(segment)
                county_windows[segment] = matching[-1]["window"]
                passage_retained = passage_retained or matching[-1].get(
                    "passage_retained", False
                )
        if not approved_segments:
            return None

        approved_by = sorted(
            {
                a["county"]
                for a in proposal["approvals"]
                if a.get("decision") == "approve"
                and set(a.get("segments", [])) & set(approved_segments)
            }
        )
        # 场景中的时段一致；若逐段调整，保留逐段窗口。
        window = proposal["window"]
        if len({tuple(w) for w in county_windows.values()}) == 1 and county_windows:
            window = next(iter(county_windows.values()))

        if pid in self.permits:
            permit = self.permits[pid]
            for segment in approved_segments:
                if segment not in permit["segments"]:
                    permit["segments"].append(segment)
                    permit["segment_states"][segment] = {
                        "state": "approved",
                        "physical_state": "unknown",
                        "state_zh": STATUS_ZH["approved"],
                    }
            permit["approved_by"] = sorted(set(permit["approved_by"] + approved_by))
            permit.setdefault("segment_windows", {}).update(county_windows)
            all_windows = list(permit["segment_windows"].values())
            if all_windows and len({tuple(w) for w in all_windows}) == 1:
                permit["window"] = all_windows[0]
            if permit.get("status") not in {
                "in_progress",
                "partially_returned",
                "awaiting_site_verification",
                "completed",
            }:
                permit["status"] = "issued"
            return permit

        permit = {
            "id": pid,
            "proposal_id": pid,
            "crew": proposal["crew"],
            "segments": approved_segments,
            "sites": proposal["sites"],
            "window": window,
            "segment_windows": county_windows,
            "approved_by": approved_by,
            "approvals": deepcopy(proposal["approvals"]),
            "status": "issued",
            "source": "service",
            "passage_retained": passage_retained,
            "segment_states": {
                s: {
                    "state": "approved",
                    "physical_state": "unknown",
                    "state_zh": STATUS_ZH["approved"],
                }
                for s in approved_segments
            },
            "site_claims": {
                site: {
                    "state": "reserved",
                    "state_zh": STATUS_ZH["reserved"],
                    "capacity": self.sites.get(site, {}).get("capacity", 1),
                }
                for site in proposal["sites"]
            },
            "site_verifications": [],
            "admission": self._new_admission(pid, self.shift_number),
            "admission_history": [],
            "created_at": at,
        }
        self.permits[pid] = permit
        self.credentials[permit["admission"]["credential_id"]] = {
            "permit": pid,
            "epoch": permit["admission"]["epoch"],
            "current": True,
        }
        self._commit(
            {
                "type": "occupancy_permit_issued",
                "permit": pid,
                "crew": permit["crew"],
                "segments": approved_segments,
                "sites": permit["sites"],
                "window": window,
                "approved_by": approved_by,
            }
        )
        self._audit("permit_issued", id=pid, segments=approved_segments)
        return permit

    def create_permit(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            pid = pick(data, "id", "permit", "ref", "permit_id") or self._next_id("p")
            if pid in self.permits:
                raise PermitError(f"许可 {pid} 已存在", code="permit_exists", status=409)
            segments = as_list(pick(data, "segments", "segment", default=[]))
            sites = as_list(pick(data, "sites", "site", default=[]))
            window = list(pick(data, "window", default=[self.now, self.now + 60]))
            self._validate_scope_ids(segments, sites)
            approved_by = as_list(pick(data, "approved_by", "counties", default=[]))
            required = set(self.counties_for_segments(segments))
            if required - set(approved_by) and not data.get("skip_county_check"):
                raise PermitError(
                    "尚未取得全部管辖县同意",
                    code="missing_county_approval",
                    status=409,
                    details={"required_counties": sorted(required), "approved_by": approved_by},
                )
            evaluation = self.evaluate(
                segments,
                sites,
                window,
                passage_retained=bool(data.get("passage_retained", False)),
            )
            if not evaluation["ok"] and not data.get("force"):
                raise PermitError(
                    "许可范围存在冲突", code="permit_conflict", status=409, details=evaluation
                )
            row = {
                "ref": pid,
                "crew": data.get("crew", "unknown-crew"),
                "segments": segments,
                "sites": sites,
                "window": window,
                "approved_by": approved_by,
                "status": data.get("status", "issued"),
                "source": data.get("source", "api"),
            }
            permit = self._seed_permit(row)
            permit["passage_retained"] = bool(data.get("passage_retained", False))
            return permit

    def reschedule(self, ref: str, data: dict[str, Any]) -> dict[str, Any]:
        """登记未开工段的改排；若带县核定，则走同一审批流程换发时段。"""
        with self.lock:
            new_window = list(pick(data, "window", default=[data.get("start"), data.get("end")]))
            if len(new_window) != 2 or new_window[0] is None or new_window[0] >= new_window[1]:
                raise PermitError("改排需要合法 window=[start,end]", code="bad_window")
            at = self.at_time(pick(data, "at", "time"))
            permit = self.permits.get(ref)
            proposal = self.proposals.get(ref)
            if permit is None and proposal is None:
                raise PermitError(f"找不到许可或申请 {ref}", code="not_found", status=404)

            scope_source = permit or proposal
            requested_segments = as_list(pick(data, "segments", "segment"))
            if not requested_segments:
                requested_segments = [
                    s
                    for s in scope_source["segments"]
                    if not permit
                    or permit["segment_states"].get(s, {}).get("state") != "returned"
                ]
            crew = data.get("crew")
            if permit and crew and permit.get("crew") != crew:
                raise PermitError(
                    "只有该许可载明的班组可以申请改排",
                    code="not_authorized_crew",
                    status=403,
                    details={"authorized_crew": permit.get("crew")},
                )

            started = []
            if permit:
                for segment in requested_segments:
                    state = permit["segment_states"].get(segment, {})
                    if state.get("state") in {"entered", "clearance_reported"} or state.get(
                        "physical_state"
                    ) == "entered":
                        if state.get("state") != "cleared" or not state.get("clearance_verified_at"):
                            started.append(segment)
            if started and not data.get("force"):
                raise PermitError(
                    "这些路段已经开工，须先等待现场腾出通路，不能直接改排",
                    code="active_segments_must_clear_path",
                    status=409,
                    details={"segments": started},
                )

            sites = as_list(pick(data, "sites", default=scope_source.get("sites", [])))
            evaluation = self.evaluate(
                requested_segments,
                sites,
                new_window,
                exclude_permit=ref if permit else None,
                passage_retained=bool(data.get("passage_retained", False)),
                at=at,
            )
            if not evaluation["ok"] and data.get("county") and not data.get("force"):
                raise PermitError(
                    "改排时段仍有冲突", code="reschedule_conflict", status=409, details=evaluation
                )

            request_row = {
                "at": at,
                "requested_by": pick(data, "by", "crew", default=crew),
                "segments": requested_segments,
                "window": new_window,
                "reason": data.get("reason", "village_window_change"),
                "evaluation": evaluation,
                "status": "pending_county_approval",
            }
            if proposal is not None:
                proposal["window"] = new_window
                proposal.setdefault("reschedule_requests", []).append(request_row)
            if permit is not None:
                permit.setdefault("reschedule_requests", []).append(request_row)
            self._audit("reschedule_requested", id=ref, **request_row)

            if data.get("county"):
                approval_payload = deepcopy(data)
                approval_payload.update(
                    {"segments": requested_segments, "window": new_window, "at": at}
                )
                approval = self.grant_approval(ref, approval_payload)
                request_row["status"] = "approved"
                return {"request": request_row, **approval}
            return {"request": request_row, "evaluation": evaluation}

    # ------------------------------------------------------- field readiness

    def confirm_readiness(self, permit_id: str, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            permit = self.get_permit(permit_id)
            at = self.at_time(pick(data, "at", "time", "seen_at"))
            ready = bool(pick(data, "ready", "is_ready", default=True))
            by = pick(data, "by", "desk", "terminal", default="control-point")
            checks = pick(data, "checks", default={}) or {}
            admission = permit["admission"]
            if admission.get("epoch") != self.shift_number:
                # 正常情况下 handover 已换发；保留防御性检查。
                self._rotate_permit_credential(permit, at)
                admission = permit["admission"]
            admission["readiness"] = {
                "ready": ready,
                "at": at,
                "by": by,
                "checks": deepcopy(checks),
                "epoch": self.shift_number,
            }
            admission["status"] = "ready" if ready else "not_ready"
            if ready:
                for segment, state in permit["segment_states"].items():
                    if state["state"] == "approved":
                        state["state"] = "ready"
                        state["state_zh"] = STATUS_ZH["ready"]
            self._audit("readiness_confirmed", id=permit_id, ready=ready, by=by, at=at)
            return {"permit": permit_id, "admission": admission}

    def activate_admission(self, permit_id: str, data: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        """激活本班准入凭证；旧班凭证或单纯回执一律不能激活。"""
        with self.lock:
            data = {**(data or {}), **kwargs}
            permit = self.get_permit(permit_id)
            at = self.at_time(pick(data, "at", "time"))
            credential = pick(data, "credential", "admission", "token", "credential_id")
            receipt = pick(data, "receipt", "partner_fact", "old_receipt")
            if credential is None and receipt is not None:
                disc = self._add_discrepancy(
                    code="receipt_cannot_activate_credential",
                    permit=permit_id,
                    at=at,
                    receipt=deepcopy(receipt) if isinstance(receipt, dict) else receipt,
                    message_zh="回执只能证明实际动作，不能激活已经换班的准入凭证",
                )
                raise PermitError(
                    "旧回执不能激活已经换班的准入凭证",
                    code="receipt_cannot_activate_credential",
                    status=409,
                    details={"discrepancy_id": disc["id"], "current_credential": permit["admission"]["credential_id"]},
                )
            if credential is not None and not self._credential_is_current(permit, credential):
                self._record_stale_credential(permit_id, credential, at, "activate")
                raise PermitError(
                    "旧准入凭证不能在换班后激活",
                    code="stale_credential",
                    status=409,
                    details={"current_credential": permit["admission"]["credential_id"]},
                )
            readiness = permit["admission"].get("readiness")
            if not readiness or not readiness.get("ready") or readiness.get("epoch") != self.shift_number:
                raise PermitError(
                    "激活准入前必须由现场管控点在本班确认进场条件",
                    code="field_readiness_required",
                    status=409,
                )
            permit["admission"]["status"] = "active"
            self._audit("admission_activated", id=permit_id, at=at)
            return {"permit": permit_id, "admission": permit["admission"]}

    def _credential_is_current(self, permit: dict[str, Any], credential: Any) -> bool:
        if credential is None:
            return True  # 可信内网角色调用；显式传入时才校验旧凭证。
        current = permit["admission"]
        if isinstance(credential, dict):
            cid = credential.get("credential_id")
            token = credential.get("token")
            epoch = credential.get("epoch")
            if epoch is not None and epoch != current["epoch"]:
                return False
            if cid is not None and cid != current["credential_id"]:
                return False
            if token is not None and token != current["token"]:
                return False
            return True
        credential = str(credential)
        return credential in {current["credential_id"], current["token"]}

    def entry_blockers(
        self, permit: dict[str, Any], segment: str, at: float
    ) -> list[dict[str, Any]]:
        blockers: list[dict[str, Any]] = []
        state = permit["segment_states"].get(segment)
        if state is None:
            blockers.append({"code": "segment_not_covered", "segment": segment})
            return blockers
        if state["state"] == "returned":
            blockers.append({"code": "segment_already_returned", "segment": segment})
        started = state.get("state") in {"entered", "clearance_reported", "cleared"} or (
            state.get("physical_state") == "entered"
        )
        segment_window = self.window_for_segment(permit, segment)
        if not point_in_interval(at, segment_window):
            blockers.append(
                {
                    "code": "outside_permit_window",
                    "at": at,
                    "window": segment_window,
                    "message_zh": "当前时刻不在该路段的许可时段内",
                }
            )
        readiness = permit["admission"].get("readiness")
        if not started and (
            not readiness
            or not readiness.get("ready")
            or readiness.get("epoch") != self.shift_number
        ):
            blockers.append(
                {
                    "code": "field_readiness_required",
                    "message_zh": "现场管控点尚未在本班确认具备进场条件",
                }
            )
        evaluation = self.evaluate(
            [segment],
            permit["sites"],
            [at, at + 1],
            exclude_permit=permit["id"],
            passage_retained=bool(permit.get("passage_retained")),
            actual_holds=True,
            at=at,
        )
        evaluation_blockers = evaluation["blockers"]
        if state.get("state") == "cleared" and state.get("clearance_verified_at") is not None:
            # 已实地确认清空后，通行窗口不再是阻断；交还手续仍需办理。
            evaluation_blockers = [
                b for b in evaluation_blockers if b.get("code") != "village_passage_conflict"
            ]
        blockers.extend(evaluation_blockers)
        return blockers

    def enter(self, permit_id: str, data: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        with self.lock:
            data = {**(data or {}), **kwargs}
            permit = self.get_permit(permit_id)
            segment = pick(data, "segment", "segments")
            if isinstance(segment, list):
                if len(segment) != 1:
                    raise PermitError("一次进场请指定一个 segment", code="segment_required")
                segment = segment[0]
            if not segment and len(permit["segments"]) == 1:
                segment = permit["segments"][0]
            if not segment:
                raise PermitError("多路段许可必须指定进场 segment", code="segment_required")
            at = self.at_time(pick(data, "at", "time", "seen_at"))
            credential = pick(data, "credential", "admission", "token", "credential_id")
            if credential is not None and not self._credential_is_current(permit, credential):
                self._record_stale_credential(permit["id"], credential, at, "enter")
                raise PermitError(
                    "旧准入凭证不能在换班后进场或激活新凭证",
                    code="stale_credential",
                    status=409,
                    details={"waiting": self.waiting_for(permit["id"], at=at)},
                )

            blockers = self.entry_blockers(permit, segment, at)
            if blockers:
                report = self.waiting_for(permit["id"], segment=segment, at=at)
                raise PermitError(
                    "暂不具备进场条件",
                    code="entry_blocked",
                    status=409,
                    details={"blockers": blockers, "waiting": report},
                )

            seg_state = permit["segment_states"][segment]
            seg_state.update(
                {
                    "state": "entered",
                    "state_zh": STATUS_ZH["entered"],
                    "physical_state": "entered",
                    "entered_at": at,
                }
            )
            for site in permit["sites"]:
                claim = permit["site_claims"].get(site)
                if claim and claim["state"] in {"reserved", "available"}:
                    claim.update({"state": "in_use", "state_zh": STATUS_ZH["in_use"], "in_use_since": at})
            permit["status"] = "in_progress"
            permit["admission"]["status"] = "entered"
            self._audit("entry_confirmed", id=permit["id"], segment=segment, at=at)
            self._commit(
                {
                    "type": "occupancy_started",
                    "permit": permit["id"],
                    "crew": permit["crew"],
                    "segment": segment,
                    "sites": permit["sites"],
                    "at": at,
                }
            )
            return {"permit": permit, "segment": segment, "entered_at": at}

    def _record_stale_credential(self, pid: str, credential: Any, at: float, action: str) -> None:
        row = {
            "id": self._next_id("disc"),
            "at": at,
            "permit": pid,
            "action": action,
            "code": "stale_credential_not_activated",
            "message_zh": "旧回执/旧凭证只能作为历史线索，不能激活换班后的准入凭证",
            "credential": credential if isinstance(credential, (str, int, type(None))) else deepcopy(credential),
            "resolved": False,
        }
        self.discrepancies.append(row)
        self._audit("stale_credential_denied", id=pid, at=at)

    # ----------------------------------------------------- field reports I/O

    def receive_report(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            payload = dict(data)
            # 兼容直接把 evidence_desk 的消息体 POST 到现场回报入口。
            if isinstance(data.get("facts"), dict):
                for key, value in data["facts"].items():
                    payload.setdefault(key, value)
                payload.setdefault("source", data.get("source"))
                payload.setdefault("received_at", data.get("received_at"))
            if isinstance(data.get("fact"), dict):
                for key, value in data["fact"].items():
                    payload.setdefault(key, value)
                payload.setdefault("source", data.get("desk") and f"partner:{data['desk']}")
            data = payload
            kind = pick(data, "kind", "type", "event_type")
            pid = pick(data, "permit", "permit_id", "ref", "request")
            segment = pick(data, "segment", "segments")
            if isinstance(segment, list):
                segment = segment[0] if segment else None
            at = self.at_time(pick(data, "at", "occurred_at", "seen_at", "checked_at", "received_at"))
            source = pick(data, "source", "terminal", "desk", default="field-terminal")
            event_id = pick(data, "event_id", "id", "message_sequence", "sequence")
            if event_id is None:
                event_id = f"{kind}:{pid}:{segment}:{at}:{source}"
            event_id = str(event_id)
            if event_id in self.seen_event_results:
                cached = deepcopy(self.seen_event_results[event_id])
                cached["idempotent_replay"] = True
                return cached

            record = {
                "event_id": event_id,
                "kind": kind,
                "permit": pid,
                "segment": segment,
                "at": at,
                "source": source,
                "disconnected_after_upload": bool(data.get("disconnected", False)),
                "raw": deepcopy(data),
                "status": "received",
            }
            self.inbox.append(record)
            result: dict[str, Any] = {
                "event_id": event_id,
                "accepted": True,
                "applied": [],
                "discrepancies": [],
            }

            credential = pick(data, "credential", "admission", "token", "credential_id")
            permit = self.permits.get(pid) if pid else None
            if credential is not None and permit is not None:
                if not self._credential_is_current(permit, credential):
                    self._record_stale_credential(pid, credential, at, f"report:{kind}")
                    result["discrepancies"].append("stale_credential_not_activated")

            if permit is None:
                discrepancy = self._add_discrepancy(
                    code="permit_not_found",
                    message=f"现场记录 {pid}/{segment} 找不到对应许可，已保留实际动作线索",
                    at=at,
                    permit=pid,
                    segment=segment,
                    source=source,
                )
                result["discrepancies"].append(discrepancy["id"])
                record["status"] = "unmatched"
                self._add_external_physical_hold(pid, segment, kind, at, source)
            elif kind in {"entry", "enter", "entered"}:
                self._apply_physical_entry(permit, segment, at, source, result)
            elif kind in {"clearance", "clear", "cleared"}:
                self._apply_clearance_report(permit, segment, at, source, data, result)
            else:
                self._add_discrepancy(
                    code="unknown_report_kind",
                    message=f"未知现场记录类型 {kind}",
                    at=at,
                    raw_kind=kind,
                )
                result["discrepancies"].append("unknown_report_kind")

            self.seen_event_results[event_id] = deepcopy(result)
            return result

    def _add_discrepancy(self, **fields: Any) -> dict[str, Any]:
        row = {
            "id": self._next_id("disc"),
            "resolved": False,
            "at": self.now,
            **deepcopy(fields),
        }
        self.discrepancies.append(row)
        return row

    def _add_external_physical_hold(
        self, pid: Any, segment: str | None, kind: Any, at: float, source: str
    ) -> None:
        state = "entered" if kind in {"entry", "enter", "entered"} else "cleared"
        self.observations.append(
            {
                "permit": pid,
                "segment": segment,
                "physical_state": state,
                "seen_at": at,
                "source": source,
                "matched_permit": False,
            }
        )

    def _apply_physical_entry(
        self,
        permit: dict[str, Any],
        segment: str | None,
        at: float,
        source: str,
        result: dict[str, Any],
    ) -> None:
        if not segment or segment not in permit["segment_states"]:
            disc = self._add_discrepancy(
                code="segment_not_covered",
                message=f"许可 {permit['id']} 未覆盖现场上报路段 {segment}",
                permit=permit["id"],
                segment=segment,
                at=at,
                source=source,
            )
            result["discrepancies"].append(disc["id"])
            return
        state = permit["segment_states"][segment]
        state.update(
            {
                "physical_state": "entered",
                "physical_seen_at": at,
                "physical_source": source,
            }
        )
        if state.get("state") in {"approved", "ready"}:
            state.update({"state": "entered", "state_zh": STATUS_ZH["entered"], "entered_at": at})
        for site in permit["sites"]:
            claim = permit["site_claims"].get(site)
            if claim:
                claim.update({"state": "in_use", "state_zh": STATUS_ZH["in_use"]})
        permit["status"] = "in_progress"
        result["applied"].append(f"physical_entry:{permit['id']}:{segment}")
        blockers = self.entry_blockers(permit, segment, at)
        # 上传记录是既成事实；阻断只形成待核差异，不回滚物理状态。
        for blocker in blockers:
            if blocker["code"] == "field_readiness_required" and source.startswith("partner:"):
                continue
            disc = self._add_discrepancy(
                code=f"actual_entry_conflicts:{blocker['code']}",
                message_zh=blocker.get("message_zh", blocker["code"]),
                permit=permit["id"],
                segment=segment,
                at=at,
                blocker=blocker,
                source=source,
            )
            result["discrepancies"].append(disc["id"])

    def _apply_clearance_report(
        self,
        permit: dict[str, Any],
        segment: str | None,
        at: float,
        source: str,
        data: dict[str, Any],
        result: dict[str, Any],
    ) -> None:
        if not segment or segment not in permit["segment_states"]:
            disc = self._add_discrepancy(
                code="segment_not_covered",
                message=f"清场记录路段 {segment} 不在许可 {permit['id']} 内",
                permit=permit["id"],
                segment=segment,
                at=at,
            )
            result["discrepancies"].append(disc["id"])
            return
        state = permit["segment_states"][segment]
        checked_at = pick(data, "checked_at", "verified_at", default=at)
        state.update(
            {
                "state": "clearance_reported",
                "state_zh": STATUS_ZH["clearance_reported"],
                "physical_state": "clearance_reported",
                "clearance_reported_at": at,
                "checked_at": checked_at,
                "clearance_source": source,
            }
        )
        result["applied"].append(f"clearance_report:{permit['id']}:{segment}")

    def apply_partner_fact(self, desk: str, fact: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            pid = fact.get("permit")
            segment = fact.get("segment")
            physical_state = fact.get("physical_state")
            seen_at = fact.get("seen_at", self.now)
            evidence_key = f"{desk}:{pid}:{segment}:{physical_state}:{seen_at}"
            if evidence_key in self.processed_messages:
                return {"status": "duplicate", "evidence_key": evidence_key}
            self.processed_messages.add(evidence_key)
            self.observations.append(
                {
                    "desk": desk,
                    "source": f"partner:{desk}",
                    **deepcopy(fact),
                    "matched_permit": pid in self.permits,
                    "activation_performed": False,
                    "activation_note": "独立回执只证明实际状态，不激活换班后的准入凭证",
                }
            )

            permit = self.permits.get(pid)
            if permit is None or not segment or segment not in permit.get("segment_states", {}):
                disc = self._add_discrepancy(
                    code="partner_fact_permit_not_found",
                    message=f"合作方 {desk} 称 {pid}/{segment} 实际为 {physical_state}，但找不到对应许可",
                    desk=desk,
                    permit=pid,
                    segment=segment,
                    physical_state=physical_state,
                    seen_at=seen_at,
                )
                return {"status": "unmatched", "discrepancy": disc, "activation_performed": False}

            state = permit["segment_states"][segment]
            if physical_state == "cleared":
                state.update(
                    {
                        "state": "cleared",
                        "state_zh": STATUS_ZH["cleared"],
                        "physical_state": "cleared",
                        "clearance_verified_at": seen_at,
                        "clearance_verified_by": desk,
                    }
                )
            elif physical_state == "entered":
                state.update(
                    {
                        "physical_state": "entered",
                        "physical_seen_at": seen_at,
                        "physical_source": f"partner:{desk}",
                    }
                )
                if state.get("state") in {"approved", "ready", "unknown"}:
                    state.update(
                        {"state": "entered", "state_zh": STATUS_ZH["entered"], "entered_at": seen_at}
                    )
                for site in permit["sites"]:
                    claim = permit["site_claims"].get(site)
                    if claim:
                        claim.update({"state": "in_use", "state_zh": STATUS_ZH["in_use"]})
                permit["status"] = "in_progress"

            # 用合作方事实解决匹配的待核差异。
            for disc in self.discrepancies:
                if (
                    not disc.get("resolved")
                    and disc.get("permit") == pid
                    and disc.get("segment") == segment
                ):
                    disc["resolved"] = True
                    disc["resolved_by"] = f"partner:{desk}"
                    disc["resolved_at"] = self.now
            self._audit(
                "partner_fact_applied",
                id=pid,
                segment=segment,
                desk=desk,
                physical_state=physical_state,
            )
            return {
                "status": "applied",
                "permit": pid,
                "segment": segment,
                "physical_state": physical_state,
                "activation_performed": False,
                "evidence_key": evidence_key,
            }

    # ------------------------------------------------------------- returning

    def return_segments(
        self, permit_id: str, data: dict[str, Any] | None = None, **kwargs: Any
    ) -> dict[str, Any]:
        with self.lock:
            data = {**(data or {}), **kwargs}
            permit = self.get_permit(permit_id)
            crew = data.get("crew")
            if crew and permit.get("crew") != crew:
                raise PermitError(
                    "只有该许可载明的班组可以提交交还",
                    code="not_authorized_crew",
                    status=403,
                    details={"authorized_crew": permit.get("crew")},
                )
            requested = as_list(pick(data, "segments", "segment"))
            if not requested:
                requested = [
                    s for s, st in permit["segment_states"].items() if st.get("state") != "returned"
                ]
            at = self.at_time(pick(data, "at", "time", "returned_at"))
            returned = []
            for segment in requested:
                state = permit["segment_states"].get(segment)
                if state is None:
                    raise PermitError(
                        f"许可 {permit_id} 不覆盖路段 {segment}",
                        code="segment_not_covered",
                        status=422,
                    )
                if state.get("state") == "returned":
                    returned.append({"segment": segment, "idempotent_replay": True})
                    continue
                state.update(
                    {
                        "state": "returned",
                        "state_zh": STATUS_ZH["returned"],
                        "returned_at": at,
                        "returned_by": pick(data, "by", "returned_by", default=permit["crew"]),
                    }
                )
                returned.append({"segment": segment, "returned_at": at})
                self._audit("segment_returned", id=permit_id, segment=segment, at=at)

            site_result = self._reassess_site_claims(permit, at, by=data.get("by"))
            unreturned = [
                s for s, st in permit["segment_states"].items() if st.get("state") != "returned"
            ]
            if not unreturned and all(
                c.get("state") == "released" for c in permit["site_claims"].values()
            ):
                permit["status"] = "completed"
            elif not unreturned:
                permit["status"] = "awaiting_site_verification"
            else:
                permit["status"] = "partially_returned"
            self._commit(
                {
                    "type": "segments_returned",
                    "permit": permit_id,
                    "crew": permit["crew"],
                    "returned": [r["segment"] for r in returned],
                    "remaining": unreturned,
                    "at": at,
                }
            )
            return {
                "permit": permit_id,
                "returned": returned,
                "remaining_segments": unreturned,
                "sites": site_result,
                "status": permit["status"],
            }

    def _reassess_site_claims(
        self, permit: dict[str, Any], at: float, *, by: str | None = None
    ) -> dict[str, Any]:
        result = {}
        for site, claim in permit.get("site_claims", {}).items():
            dependent = self._dependent_segments_for_claim(permit, site)
            if dependent:
                claim["state"] = "in_use" if claim.get("state") != "in_use" else claim["state"]
                claim["state_zh"] = STATUS_ZH["in_use"]
                result[site] = {
                    "released": False,
                    "reason": "site_still_dependent",
                    "dependent_segments": dependent,
                    "message_zh": f"辅助点 {site} 仍被未完成工序依赖：{', '.join(dependent)}",
                }
                continue

            verified_clear = any(
                v.get("site") == site
                and v.get("state") == "clear"
                and v.get("at", 0) >= min(
                    (
                        st.get("returned_at")
                        for st in permit["segment_states"].values()
                        if st.get("returned_at") is not None
                    ),
                    default=0,
                )
                for v in permit.get("site_verifications", [])
            ) or any(
                v.get("site") == site and v.get("state") == "clear" and v.get("force")
                for v in permit.get("site_verifications", [])
            )
            if verified_clear:
                claim.update(
                    {
                        "state": "released",
                        "state_zh": STATUS_ZH["released"],
                        "released_at": at,
                        "released_by": by or claim.get("verified_by", "control-point"),
                    }
                )
                result[site] = {"released": True, "released_at": at}
            else:
                claim.update(
                    {
                        "state": "pending_verification",
                        "state_zh": STATUS_ZH["pending_verification"],
                        "requested_at": at,
                    }
                )
                result[site] = {
                    "released": False,
                    "reason": "field_verification_required",
                    "message_zh": f"相关工序已完成，但 {site} 须实地核对清空后才能释放",
                    "verify_endpoint": "POST /field/site-checks",
                }
        return result

    def verify_site(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            site = pick(data, "site", "site_id")
            if not site:
                raise PermitError("缺少 site", code="site_required")
            state = pick(data, "state", "physical_state", default="clear")
            at = self.at_time(pick(data, "at", "time", "seen_at", "checked_at"))
            by = pick(data, "by", "desk", "terminal", default="control-point")
            permit_id = pick(data, "permit", "permit_id")
            verification = {
                "site": site,
                "state": "clear" if state in {"clear", "cleared"} else "occupied",
                "at": at,
                "by": by,
                "permit": permit_id,
                "force": bool(data.get("force", False)),
            }
            self._audit("site_checked", site=site, state=verification["state"], at=at, by=by)
            if verification["state"] != "clear":
                disc = self._add_discrepancy(
                    code="site_not_clear",
                    message=f"实地核对显示 {site} 仍被占用，不能释放",
                    site=site,
                    at=at,
                    by=by,
                )
                return {"verification": verification, "released": [], "discrepancy": disc}

            released = []
            for pid, permit in self.permits.items():
                if permit_id and pid != permit_id:
                    continue
                claim = permit.get("site_claims", {}).get(site)
                if not claim or claim.get("state") == "released":
                    continue
                permit.setdefault("site_verifications", []).append(verification)
                result = self._reassess_site_claims(permit, at, by=by)
                if result.get(site, {}).get("released"):
                    released.append({"permit": pid, **result[site]})
                    if all(
                        st.get("state") == "returned"
                        for st in permit["segment_states"].values()
                    ) and all(
                        c.get("state") == "released"
                        for c in permit["site_claims"].values()
                    ):
                        permit["status"] = "completed"
            return {"verification": verification, "released": released}

    # -------------------------------------------------------- schedule/Village

    def apply_schedule_change(
        self,
        village: str,
        before: list[float] | None,
        now_window: list[float],
        *,
        at: float | None = None,
        source: str | None = None,
        sequence: int | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            before = list(before or [])
            now_window = list(now_window)
            windows = self.village_windows.setdefault(village, [])
            if before and before in windows:
                windows.remove(before)
            if now_window not in windows:
                windows.append(now_window)
            windows.sort()
            change = {
                "sequence": sequence,
                "received_at": self.at_time(at),
                "at": self.at_time(at),
                "source": source,
                "village": village,
                "before": before,
                "now": now_window,
            }
            self.schedule_changes.append(change)
            self._audit("schedule_changed", **change)
            return change

    def schedule_impact(
        self, village: str | None = None, at: float | None = None
    ) -> dict[str, Any]:
        with self.lock:
            at = self.at_time(at)
            items = []

            # 已发证许可。
            for pid, permit in self.permits.items():
                for segment, state in permit["segment_states"].items():
                    if state.get("state") == "returned":
                        continue
                    seg_village = self.village_for_segment(segment)
                    if village and seg_village != village:
                        continue
                    segment_window = self.window_for_segment(permit, segment)
                    for passage in self.village_windows.get(seg_village, []):
                        hit = overlap_span(segment_window, passage)
                        if not hit:
                            continue
                        items.append(
                            self._impact_item(
                                kind="permit",
                                ref=pid,
                                crew=permit["crew"],
                                segment=segment,
                                village=seg_village,
                                window=segment_window,
                                passage=passage,
                                overlap=hit,
                                state=state,
                                at=at,
                            )
                        )

            # 尚未发证的申请也可以提前改排。
            for pid, proposal in self.proposals.items():
                if pid in self.permits:
                    continue
                for segment in proposal["segments"]:
                    seg_village = self.village_for_segment(segment)
                    if village and seg_village != village:
                        continue
                    for passage in self.village_windows.get(seg_village, []):
                        hit = overlap_span(proposal["window"], passage)
                        if hit:
                            items.append(
                                self._impact_item(
                                    kind="proposal",
                                    ref=pid,
                                    crew=proposal["crew"],
                                    segment=segment,
                                    village=seg_village,
                                    window=proposal["window"],
                                    passage=passage,
                                    overlap=hit,
                                    state={"state": "not_approved", "physical_state": "unknown"},
                                    at=at,
                                )
                            )

            can_reschedule = [i for i in items if i["classification"] == "can_reschedule_before_start"]
            must_wait = [i for i in items if i["classification"] in {
                "active_must_clear_path",
                "clearance_reported_pending_verification",
            }]
            clear_verified = [i for i in items if i["classification"] == "clear_path_verified"]
            return {
                "at": at,
                "village": village,
                "windows": self.village_windows,
                "items": items,
                "can_reschedule": can_reschedule,
                "must_wait_for_clear_path": must_wait,
                "clear_path_verified": clear_verified,
            }

    def _impact_item(
        self,
        *,
        kind: str,
        ref: str,
        crew: str,
        segment: str,
        village: str,
        window: list[float],
        passage: list[float],
        overlap: list[float],
        state: dict[str, Any],
        at: float,
    ) -> dict[str, Any]:
        operational = state.get("state")
        physical = state.get("physical_state")
        verified_clear = bool(state.get("clearance_verified_at")) or physical == "cleared"
        reported_clear = operational == "clearance_reported" or physical == "clearance_reported"
        started = operational in {"entered", "clearance_reported", "cleared", "in_progress"} or physical == "entered"

        if not started:
            classification = "can_reschedule_before_start"
            zh = "尚未开工，可改排到不冲突时段"
            action = "由班组提交新时段，相关县重新核定"
        elif verified_clear and state.get("clearance_verified_at", -1) < passage[0]:
            classification = "clear_path_verified"
            zh = "实地回执已确认清出通路，可办理交还并保障通行"
            action = "班组提交逐段交还；如需复工，重新确认进场条件"
        elif reported_clear:
            classification = "clearance_reported_pending_verification"
            zh = "已有清场上报，但尚待独立/实地核对，须先完成核对并腾出通路"
            action = "值班台立即向现场/合作方核对，未确认前按通路未腾出处理"
        else:
            classification = "active_must_clear_path"
            zh = "已经开工，须先腾出通路，不能直接改排"
            action = "现场在通行窗口开始前清场，上传清场记录并实地核对"

        return {
            "kind": kind,
            "ref": ref,
            "crew": crew,
            "segment": segment,
            "village": village,
            "work_window": window,
            "passage_window": passage,
            "overlap": overlap,
            "current_state": operational,
            "physical_state": physical,
            "classification": classification,
            "classification_zh": zh,
            "recommended_action": action,
        }

    # --------------------------------------------------------- waiting/board

    def waiting_for(
        self, ref: str | None = None, *, permit: str | None = None, crew: str | None = None,
        segment: str | None = None, at: float | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            at = self.at_time(at)
            target = ref or permit
            if target is None and crew is None:
                return self.global_waiting(at=at)
            if crew is not None and target is None:
                return self.global_waiting(crew=crew, at=at)

            if target in self.permits:
                return self._permit_waiting(self.permits[target], at, segment=segment)
            if target in self.proposals:
                return self._proposal_waiting(self.proposals[target], at)
            raise PermitError(
                f"找不到许可或申请 {target}", code="not_found", status=404
            )

    def _proposal_waiting(self, proposal: dict[str, Any], at: float) -> dict[str, Any]:
        conditions = []
        for segment in proposal["segments"]:
            county = self.county_for_segment(segment)
            formal = [
                a
                for a in proposal["approvals"]
                if a.get("decision") == "approve"
                and a.get("county") == county
                and segment in a.get("segments", [])
            ]
            if not formal:
                tentative = any(
                    h.get("county") == county for h in proposal.get("external_hints", [])
                )
                conditions.append(
                    {
                        "code": "county_approval_required",
                        "county": county,
                        "segment": segment,
                        "tentative_only": tentative,
                        "message_zh": (
                            f"{county} 县目前只有临时意向，需正式核定 {segment}"
                            if tentative
                            else f"等待 {county} 县核定 {segment}"
                        ),
                    }
                )
        evaluation = self.evaluate(proposal["segments"], proposal["sites"], proposal["window"], at=at)
        conditions.extend(evaluation["blockers"])
        return {
            "ref": proposal["id"],
            "crew": proposal["crew"],
            "can_enter": False,
            "stage": "proposal",
            "conditions": conditions,
            "next_actions": [self._action_for_condition(c) for c in conditions],
        }

    def _permit_waiting(
        self, permit: dict[str, Any], at: float, *, segment: str | None = None
    ) -> dict[str, Any]:
        conditions: list[dict[str, Any]] = []
        segment_reports = []
        candidates = [segment] if segment else [
            s for s, st in permit["segment_states"].items() if st.get("state") != "returned"
        ]
        can_enter_any = False
        can_continue_any = False
        for seg in candidates:
            state = permit["segment_states"].get(seg, {})
            already_started = state.get("state") in {
                "entered",
                "clearance_reported",
                "cleared",
            } or state.get("physical_state") == "entered"
            blockers = self.entry_blockers(permit, seg, at)
            report = {
                "segment": seg,
                "already_started": already_started,
                "blockers": blockers,
            }
            if already_started:
                report["can_continue"] = not blockers
                report["can_enter"] = False
                if not blockers:
                    can_continue_any = True
            else:
                report["can_enter"] = not blockers
                report["can_continue"] = False
                if not blockers:
                    can_enter_any = True
            segment_reports.append(report)
            conditions.extend(blockers)

        # 去重条件，保留具体持有方。
        unique = []
        seen = set()
        for condition in conditions:
            key = json.dumps(condition, ensure_ascii=False, sort_keys=True, default=str)
            if key not in seen:
                seen.add(key)
                unique.append(condition)
        return {
            "ref": permit["id"],
            "permit": permit["id"],
            "crew": permit["crew"],
            "at": at,
            "stage": "permit",
            "status": permit["status"],
            "can_enter": can_enter_any,
            "can_continue": can_continue_any,
            "segment_reports": segment_reports,
            "conditions": unique,
            "next_actions": [self._action_for_condition(c) for c in unique],
            "current_credential": {
                "epoch": permit["admission"]["epoch"],
                "credential_id": permit["admission"]["credential_id"],
                "status": permit["admission"]["status"],
            },
        }

    def _action_for_condition(self, condition: dict[str, Any]) -> dict[str, Any]:
        code = condition.get("code")
        if code == "shared_site_conflict":
            holders = ", ".join(
                f"{h.get('permit')}（剩余依赖路段 {','.join(h.get('active_segments', [])) or '未标明'}）"
                for h in condition.get("held_by", [])
            )
            return {
                "code": code,
                "action_zh": f"等待共享辅助点 {condition.get('site')} 清空；当前持有：{holders}",
                "earliest_available_at": condition.get("earliest_available_at"),
            }
        if code == "segment_conflict":
            holders = ", ".join(h.get("permit", "?") for h in condition.get("conflicts", []))
            return {"code": code, "action_zh": f"等待冲突路段解除：{holders}"}
        if code == "village_passage_conflict":
            return {
                "code": code,
                "action_zh": f"避开 {condition.get('village')} 通行窗口 {condition.get('passage_window')}，或由县核定保留通行",
            }
        if code == "field_readiness_required":
            return {"code": code, "action_zh": "请现场管控点完成查验并调用 /permits/{id}/readiness"}
        if code == "county_approval_required":
            return {"code": code, "action_zh": condition.get("message_zh")}
        if code == "outside_permit_window":
            return {"code": code, "action_zh": "在许可时段内进场，或申请改期/延期"}
        return {"code": code, "action_zh": condition.get("message_zh", code)}

    def global_waiting(self, crew: str | None = None, at: float | None = None) -> dict[str, Any]:
        at = self.at_time(at)
        blocked = []
        continuable = []
        for pid, permit in self.permits.items():
            if crew and permit.get("crew") != crew:
                continue
            if permit["status"] in {"completed", "rejected", "revoked"}:
                continue
            report = self._permit_waiting(permit, at)
            actionable = report["can_enter"] or report["can_continue"]
            if actionable:
                continuable.append(
                    {
                        "permit": pid,
                        "crew": permit["crew"],
                        "status": permit["status"],
                        "can_enter": report["can_enter"],
                        "can_continue": report["can_continue"],
                        "segments": permit["segments"],
                        "sites": permit["sites"],
                    }
                )
            if not actionable:
                blocked.append(report)
        if not crew:
            for pid, proposal in self.proposals.items():
                if pid in self.permits or proposal.get("status") == "rejected":
                    continue
                if crew and proposal.get("crew") != crew:
                    continue
                blocked.append(self._proposal_waiting(proposal, at))
        return {"at": at, "crew": crew, "blocked": blocked, "continuable": continuable}

    def board(self, at: float | None = None) -> dict[str, Any]:
        with self.lock:
            at = self.at_time(at)
            waiting = self.global_waiting(at=at)
            impacts = self.schedule_impact(at=at)
            return {
                "service": "road-maintenance-permit-desk",
                "now": at,
                "shift": self.shift_number,
                "counties": sorted({m.get("manager") for m in self.segments.values() if m.get("manager")}),
                "segments": self.segments,
                "sites": self.sites,
                "permits": list(self.permits.values()),
                "proposals": list(self.proposals.values()),
                "continuable": waiting["continuable"],
                "waiting": waiting["blocked"],
                "schedule_impacts": impacts,
                "pending_field_actions": self.pending_field_actions(),
                "returnable_by": self.returnable_by(),
                "discrepancies": self.discrepancies,
            }

    # ------------------------------------------------------------- handover

    def pending_field_actions(self) -> list[dict[str, Any]]:
        actions = []
        for pid, permit in self.permits.items():
            for segment, state in permit["segment_states"].items():
                if state.get("state") == "clearance_reported" and not state.get("clearance_verified_at"):
                    actions.append(
                        {
                            "type": "verify_segment_clearance",
                            "permit": pid,
                            "segment": segment,
                            "crew": permit["crew"],
                            "reported_at": state.get("clearance_reported_at"),
                            "checked_at": state.get("checked_at"),
                            "source": state.get("clearance_source"),
                            "suggested_partner_desk": self._desk_for_permit_sites(permit),
                        }
                    )
            for site, claim in permit["site_claims"].items():
                if claim.get("state") == "pending_verification":
                    actions.append(
                        {
                            "type": "verify_shared_site_release",
                            "permit": pid,
                            "site": site,
                            "crew": permit["crew"],
                            "requested_at": claim.get("requested_at"),
                            "endpoint": "POST /field/site-checks",
                        }
                    )
        for key, status in self.evidence_status.items():
            if status.get("state") == "pending":
                actions.append(
                    {
                        "type": "retry_partner_receipt",
                        "query": key,
                        "detail": status,
                        "endpoint": "POST /sync/partner",
                    }
                )
        for disc in self.discrepancies:
            if not disc.get("resolved"):
                actions.append({"type": "resolve_discrepancy", **disc})
        return actions

    def _desk_for_permit_sites(self, permit: dict[str, Any]) -> str | None:
        for site in permit.get("sites", []):
            digits = "".join(ch for ch in site if ch.isdigit())
            if digits:
                return f"checkpoint-{digits}"
        return None

    def returnable_by(self) -> list[dict[str, Any]]:
        result = []
        for pid, permit in self.permits.items():
            if permit["status"] in {"completed", "rejected", "revoked"}:
                continue
            segments = [
                s for s, st in permit["segment_states"].items() if st.get("state") != "returned"
            ]
            if not segments:
                continue
            result.append(
                {
                    "permit": pid,
                    "crew": permit["crew"],
                    "role": "crew",
                    "segments": segments,
                    "segment_states": {
                        s: permit["segment_states"][s].get("state") for s in segments
                    },
                    "can_submit": True,
                    "endpoint": f"POST /permits/{pid}/return",
                    "required_field": "segments",
                }
            )
        return result

    def shift_report(self) -> dict[str, Any]:
        return {
            "shift": deepcopy(self.shift),
            "open_commitments": self._open_commitments(),
            "pending_field_actions": self.pending_field_actions(),
            "returnable_by": self.returnable_by(),
            "waiting": self.global_waiting(),
            "workflow_continues": True,
            "next_steps": [
                "继续 POST /proposals 受理下一段施工",
                "相关县 POST /proposals/{id}/approvals",
                "现场 POST /permits/{id}/readiness",
                "班组 POST /permits/{id}/enter 与 /return",
            ],
        }

    def _open_commitments(self) -> list[dict[str, Any]]:
        rows = []
        for pid, permit in self.permits.items():
            if permit["status"] in {"completed", "rejected", "revoked"}:
                continue
            rows.append(
                {
                    "permit": pid,
                    "crew": permit["crew"],
                    "segments": [
                        s
                        for s, st in permit["segment_states"].items()
                        if st.get("state") != "returned"
                    ],
                    "sites": [
                        site
                        for site, claim in permit["site_claims"].items()
                        if claim.get("state") != "released"
                    ],
                    "window": permit["window"],
                    "approved_by": permit["approved_by"],
                    "status": permit["status"],
                }
            )
        return rows

    def handover(self, data: dict[str, Any] | None = None, **kwargs: Any) -> dict[str, Any]:
        with self.lock:
            data = {**(data or {}), **kwargs}
            at = self.at_time(pick(data, "at", "time", "handover_at"))
            by = pick(data, "by", "officer", default="duty-desk")
            report = self.shift_report()
            report["shift"]["closed_at"] = at
            report["shift"]["closed_by"] = by
            report["handover_note"] = data.get("note", "")
            self.shift_reports.append(deepcopy(report))

            old_number = self.shift_number
            self.shift_number += 1
            self.shift = self._new_shift(self.shift_number, started_at=at)
            for permit in self.permits.values():
                self._rotate_permit_credential(permit, at)
            self._audit("shift_handover", from_shift=old_number, to_shift=self.shift_number, at=at, by=by)
            return {
                "completed_shift": report,
                "current_shift": {
                    "number": self.shift_number,
                    "started_at": at,
                    "status": "on_duty",
                },
            }

    def _rotate_permit_credential(self, permit: dict[str, Any], at: float) -> None:
        old = permit.get("admission")
        if old:
            old["current"] = False
            old["status"] = "superseded"
            old["superseded_at"] = at
            permit.setdefault("admission_history", []).append(deepcopy(old))
            cid = old.get("credential_id")
            if cid in self.credentials:
                self.credentials[cid]["current"] = False
        new = self._new_admission(permit["id"], self.shift_number)
        new["issued_at"] = at
        # 已实际进场的状态不因换班丢失，但新路段进场仍需新的现场确认。
        if any(
            st.get("state") in {"entered", "clearance_reported", "cleared"}
            or st.get("physical_state") == "entered"
            for st in permit["segment_states"].values()
        ):
            new["status"] = "physical_state_inherited_new_entry_needs_check"
        permit["admission"] = new
        self.credentials[new["credential_id"]] = {
            "permit": permit["id"],
            "epoch": new["epoch"],
            "current": True,
        }

    # ------------------------------------------------------------- evidence

    def ingest_message(self, message: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            sequence = message.get("sequence")
            if sequence in self.processed_messages:
                return {"status": "duplicate", "sequence": sequence}
            if sequence is not None:
                self.processed_messages.add(sequence)
                self.message_cursor = max(self.message_cursor, sequence)
            facts = message.get("facts", {})
            kind = facts.get("kind")
            source = message.get("source")
            received_at = message.get("received_at", self.now)
            result: dict[str, Any] = {"sequence": sequence, "kind": kind}

            if kind in {"entry", "clearance"}:
                report = {
                    "event_id": f"message-{sequence}",
                    "kind": kind,
                    "permit": facts.get("permit"),
                    "segment": facts.get("segment"),
                    "at": facts.get("checked_at", received_at),
                    "checked_at": facts.get("checked_at"),
                    "source": source,
                }
                result["report"] = self.receive_report(report)
            elif kind == "tentative_approval":
                county = source.split("-")[-1] if source else None
                result["approval"] = self.record_tentative_approval(
                    facts.get("request"),
                    county,
                    site=facts.get("site"),
                    at=received_at,
                    source=source,
                )
            elif kind == "track_window":
                village = facts.get("village")
                if not village and source and source.startswith("village-"):
                    village = source.split("village-", 1)[1]
                result["schedule_change"] = self.apply_schedule_change(
                    village,
                    facts.get("before"),
                    facts.get("now"),
                    at=received_at,
                    source=source,
                    sequence=sequence,
                )
            else:
                result["status"] = "ignored_unknown_kind"
            self._audit("message_ingested", sequence=sequence, kind=kind)
            return result

    def ingest_messages(self, messages: list[dict[str, Any]]) -> dict[str, Any]:
        results = [self.ingest_message(m) for m in messages]
        return {"processed": len(results), "results": results, "cursor": self.message_cursor}

    def _http_json(self, url: str) -> tuple[int, Any]:
        try:
            with urlopen(url, timeout=2.5) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except Exception:
                payload = {"status": "http_error"}
            return exc.code, payload
        except (URLError, TimeoutError, OSError) as exc:
            return 0, {"status": "evidence_unreachable", "error": str(exc)}

    def sync_messages(
        self, *, after: int | None = None, size: int = 100, evidence_url: str | None = None
    ) -> dict[str, Any]:
        base = (evidence_url or self.evidence_url or "").rstrip("/")
        after = self.message_cursor if after is None else after
        if base:
            url = f"{base}/messages?" + urlencode({"after": after, "size": size})
            status, payload = self._http_json(url)
            if status == 200:
                ingested = self.ingest_messages(payload.get("messages", []))
                self.message_cursor = payload.get("cursor", self.message_cursor)
                ingested["cursor"] = self.message_cursor
                ingested["source"] = "evidence_desk"
                return ingested
            if status != 0:
                self.evidence_status["messages"] = {"state": "failed", "status": status, "payload": payload}
                raise PermitError("读取资料台消息失败", code="evidence_messages_failed", status=502, details=payload)
            # status == 0：资料台不可达，回退到本 data 目录中的同一批到达事实。

        local_messages = self._read_local_messages()
        page = local_messages[after:after + size]
        ingested = self.ingest_messages(page)
        self.message_cursor = page[-1]["sequence"] if page else after
        ingested["cursor"] = self.message_cursor
        ingested["source"] = "local_data_fallback"
        return ingested

    def _read_local_messages(self) -> list[dict[str, Any]]:
        if self.data_folder:
            path = self.data_folder / "messages.json"
            if path.exists():
                return read_json(path)
        return []

    def _local_partner_query(self, action: str, desk: str) -> tuple[int, dict[str, Any]]:
        if not self.data_folder:
            return 404, {"status": "unknown_request"}
        path = self.data_folder / "partner-queries.json"
        if not path.exists():
            return 404, {"status": "unknown_request"}
        for row in read_json(path):
            if row.get("action") == action and row.get("desk") == desk:
                key = f"{action}:{desk}"
                if row.get("unavailable_first") and key not in self.local_transient_seen:
                    self.local_transient_seen.add(key)
                    return 503, {"status": "temporarily_unavailable"}
                return 200, {"fact": row["fact"]}
        return 404, {"status": "unknown_request"}

    def partner_desks_from_data(self) -> list[dict[str, str]]:
        if self.data_folder:
            path = self.data_folder / "partner-queries.json"
            if path.exists():
                rows = read_json(path)
                return [{"action": r.get("action", "query-field"), "desk": r["desk"]} for r in rows]
        return [
            {"action": "query-field", "desk": "checkpoint-4"},
            {"action": "query-field", "desk": "checkpoint-5"},
        ]

    def sync_partner(
        self,
        desks: list[str | dict[str, str]] | None = None,
        *,
        evidence_url: str | None = None,
    ) -> dict[str, Any]:
        base = (evidence_url or self.evidence_url or "").rstrip("/")
        if desks is None:
            queries = self.partner_desks_from_data()
        else:
            queries = []
            for desk in desks:
                queries.append(desk if isinstance(desk, dict) else {"action": "query-field", "desk": desk})

        results = []
        for query in queries:
            action = query.get("action", "query-field")
            desk = query["desk"]
            key = f"{action}:{desk}"
            if base:
                url = f"{base}/partner?" + urlencode({"action": action, "desk": desk})
                status, payload = self._http_json(url)
            else:
                status, payload = 0, {"status": "evidence_url_not_configured"}
            if status == 0:
                status, payload = self._local_partner_query(action, desk)
                source = "local_data_fallback"
            else:
                source = "evidence_desk"
            if status == 503:
                self.evidence_status[key] = {"state": "pending", "status": 503, "source": source}
                results.append({"query": key, "status": "temporarily_unavailable", "retry": True, "source": source})
            elif status == 200:
                self.evidence_status[key] = {"state": "ok", "status": 200, "source": source}
                applied = self.apply_partner_fact(desk, payload["fact"])
                results.append({"query": key, "status": "applied", "source": source, "result": applied})
            else:
                results.append({"query": key, "status": "error", "http_status": status, "payload": payload})
        return {"results": results}

    # ------------------------------------------------------------- snapshot

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            return {
                "now": self.now,
                "shift_number": self.shift_number,
                "shift": self.shift,
                "shift_reports": self.shift_reports,
                "register": self.register,
                "segments": self.segments,
                "sites": self.sites,
                "village_windows": self.village_windows,
                "schedule_changes": self.schedule_changes,
                "proposals": self.proposals,
                "permits": self.permits,
                "audit": self.audit,
                "inbox": self.inbox,
                "observations": self.observations,
                "discrepancies": self.discrepancies,
                "message_cursor": self.message_cursor,
                "evidence_status": self.evidence_status,
            }


def build_fixture_store(*, evidence_url: str | None = None) -> PermitStore:
    """构造带合成台账和已到达消息事实的场景存储。"""
    folder = DATA
    store = PermitStore(
        read_json(folder / "register.json"),
        data_folder=folder,
        evidence_url=evidence_url,
        now=141,
    )
    store.ingest_messages(read_json(folder / "messages.json"))
    return store
