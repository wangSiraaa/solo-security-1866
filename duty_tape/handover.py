"""Joint-custody handover drill layered on the recovered duty terminal.

The real receiving machine (:class:`duty_tape.receiver.RecoveryTerminal`)
produces a *successfully recovered* duty roster (班册) together with the exact
receipted locker table (实柜表) it pins.  This module builds an on-site joint
custody exercise on top of that trustworthy pair.

Domain mapping
--------------
班册 / 实柜表       recovered ``duty`` roster + the ``lockers`` table it pins
真实职位             a person's real post, resolved from that recovered pair
接收员 / 监督员      the two *distinct* roles needed to open a file category
拍 / 时段            one ordered open beat at the venue
留柜                the beat where the item must stay in its locker
领出 / 真实签领      final signed pickup, only allowed at the last beat
班组长 / 班长        an approved shift leader allowed to query the drill

Rules encoded here
------------------
* Every open beat needs a *receiver* and a *supervisor*.
  The same person may not hold both roles (同一人不可兼两位), and the two duties
  may not come from the same real cabinet (两个职责不得从同一实柜拿).
* If the tape only carries role *text* but the recovered real posts put both
  roles on one cabinet, the two are equivalent (两位等同) and that pair is
  rejected and reported as an example.
* Adjacent receiving combos must overlap: if every member changes, physical
  responsibility breaks.  The shared member carries the item and signs
  (前后共有的一名值守人亲自带件并签接).  Only the final beat may withdraw
  (末拍才可领出).
* Two methods:
    - ``presigned``: the whole chain is signed up front.  Each person confirms
      occupancy from the start and a real handover time is written at each
      boundary.  A temporary departure voids the remaining reservation.
    - ``onsite``: each boundary is arranged from current on-site evidence.  An
      already-handed-over person still present lets you re-assign on the fly,
      but an *offline* duty desk with no signature for the beat must not
      dispatch the item (拒发).
* Evidence recorded after a beat ended cannot back-fill an earlier gap
  (不能拿事后补名册填早先的空档).

The module is pure apart from :class:`LeaderRoster`, which persists the
allow-list of approved shift leaders (获准的班长) on disk.  Ordinary duty lookup
continues to use the existing :class:`QueryEndpoint` entry point untouched.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Sequence, Tuple

from .query import QueryEndpoint


class HandoverError(RuntimeError):
    """Base error for the handover drill."""


class AuthorizationError(HandoverError):
    """Raised when a non-approved shift leader asks for a gated result."""


# --------------------------------------------------------------------------- #
# Time helpers
# --------------------------------------------------------------------------- #


def _dt(value: str | None) -> datetime | None:
    if value is None:
        return None
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _le(a: str | None, b: str | None) -> bool:
    da, db = _dt(a), _dt(b)
    if da is not None and db is not None:
        return da <= db
    return str(a) <= str(b)


def _lt(a: str | None, b: str | None) -> bool:
    da, db = _dt(a), _dt(b)
    if da is not None and db is not None:
        return da < db
    return str(a) < str(b)


def _norm(ref: str) -> str:
    return str(ref).strip().casefold()


# --------------------------------------------------------------------------- #
# Real posts resolved from the recovered roster + locker table
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Station:
    """A person's real post, resolved from the recovered duty/locker pair."""

    person_id: str
    name: str
    locker_id: str
    locker_number: str


@dataclass(frozen=True)
class PostIndex:
    """Person reference -> real :class:`Station`.

    Built only from a successfully recovered roster.  A person with no
    resolvable real locker is *not* in the index and therefore cannot serve.
    """

    by_ref: Mapping[str, Station]

    def resolve(self, ref: str) -> Station | None:
        return self.by_ref.get(_norm(ref))

    def resolve_many(self, refs: Iterable[str]) -> List[Station]:
        out: List[Station] = []
        for ref in refs:
            s = self.resolve(ref)
            if s is not None:
                out.append(s)
        return out


def build_post_index(roster_rows: Sequence[Mapping[str, Any]]) -> PostIndex:
    """Index a recovered roster (``QueryEndpoint.duty_roster`` rows).

    Each row already joins the contact name and the *pinned* locker number, so
    the station is the person's true post at this venue.
    """

    by_ref: Dict[str, Station] = {}
    for row in roster_rows:
        locker_id = row.get("locker_id")
        locker_number = row.get("locker_number")
        person_id = row.get("person_id") or row.get("name")
        if not person_id or not locker_id or locker_number is None:
            continue
        station = Station(
            person_id=str(person_id),
            name=str(row.get("name") or person_id),
            locker_id=str(locker_id),
            locker_number=str(locker_number),
        )
        by_ref[_norm(station.person_id)] = station
        by_ref[_norm(station.name)] = station
    return PostIndex(by_ref)


# --------------------------------------------------------------------------- #
# Venue plan and beats
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class OpenSlot:
    """One open beat held by the partner hall."""

    slot: str
    starts_at: str
    ends_at: str
    candidates: Tuple[str, ...] = ()  # people on duty at this hall for the slot
    allowed_categories: frozenset[str] = frozenset()


@dataclass(frozen=True)
class VenuePlan:
    """The partner hall's on-duty open slots and allowed handover categories."""

    venue: str
    slots: Tuple[OpenSlot, ...]


@dataclass(frozen=True)
class Beat:
    """One open beat enriched with real posts recovered from the tape."""

    slot: str
    starts_at: str
    ends_at: str
    stations: Tuple[Station, ...]
    unresolved: Tuple[str, ...] = ()
    allowed_categories: frozenset[str] = frozenset()
    requested_category: str | None = None
    # Optional role *text* carried by the tape: ((person_ref, "receiver"|"supervisor"), ...)
    claimed_roles: Tuple[Tuple[str, str], ...] = ()

    def station(self, ref: str) -> Station | None:
        key = _norm(ref)
        for s in self.stations:
            if _norm(s.person_id) == key or _norm(s.name) == key:
                return s
        return None


def build_beats(
    plan: VenuePlan,
    posts: PostIndex,
    *,
    requested_categories: Mapping[str, str] | None = None,
    claimed_roles: Mapping[str, Sequence[Tuple[str, str]]] | None = None,
) -> List[Beat]:
    """Resolve each slot's candidates to real posts using the recovered index."""

    requested_categories = requested_categories or {}
    claimed_roles = claimed_roles or {}
    beats: List[Beat] = []
    for slot in plan.slots:
        stations: List[Station] = []
        unresolved: List[str] = []
        seen: set[str] = set()
        for ref in slot.candidates:
            st = posts.resolve(ref)
            if st is None:
                unresolved.append(str(ref))
                continue
            if st.person_id in seen:
                continue
            seen.add(st.person_id)
            stations.append(st)
        beats.append(
            Beat(
                slot=slot.slot,
                starts_at=slot.starts_at,
                ends_at=slot.ends_at,
                stations=tuple(stations),
                unresolved=tuple(unresolved),
                allowed_categories=slot.allowed_categories,
                requested_category=requested_categories.get(slot.slot),
                claimed_roles=tuple(claimed_roles.get(slot.slot, ())),
            )
        )
    return beats


# --------------------------------------------------------------------------- #
# Role separation
# --------------------------------------------------------------------------- #


def _valid_pair(a: Station, b: Station) -> bool:
    # Same person may not hold both roles, and the two duties may not come from
    # the same *real* cabinet.  ``locker_number`` is the physical cabinet: two
    # distinct locker ids that resolve to one cabinet are still one cabinet.
    return a.person_id != b.person_id and a.locker_number != b.locker_number


def receiver_pairs(beat: Beat) -> List[Tuple[Station, Station]]:
    """All pairs that may jointly receive at this beat (distinct people+cabinets)."""

    pairs: List[Tuple[Station, Station]] = []
    for i, a in enumerate(beat.stations):
        for b in beat.stations[i + 1 :]:
            if _valid_pair(a, b):
                pairs.append((a, b))
    return pairs


def receivers_by_slot(beats: Sequence[Beat]) -> Dict[str, List[Dict[str, Any]]]:
    """Which two people may commit to receive at each time slot (本馆 view)."""

    out: Dict[str, List[Dict[str, Any]]] = {}
    for beat in beats:
        out[beat.slot] = [
            {
                "people": [a.name, b.name],
                "person_ids": [a.person_id, b.person_id],
                "lockers": [a.locker_number, b.locker_number],
            }
            for a, b in receiver_pairs(beat)
        ]
    return out


def equivalent_role_examples(beats: Sequence[Beat]) -> List[Dict[str, Any]]:
    """Mounted-tape role text whose two roles collapse onto one real post.

    角色文字存在，但按恢复出的实柜别，两位等同（同人 / 同柜）—— 这样写着的
    组合不能开这一类的文件。
    """

    examples: List[Dict[str, Any]] = []
    for beat in beats:
        if not beat.claimed_roles:
            continue
        # claimed_roles entries are (person_ref, "receiver"|"supervisor").
        roles: Dict[str, str] = {}
        for person_ref, role in beat.claimed_roles:
            roles[str(role)] = str(person_ref)
        receiver_ref = roles.get("receiver")
        supervisor_ref = roles.get("supervisor")
        if receiver_ref is None or supervisor_ref is None:
            continue
        receiver = beat.station(receiver_ref)
        supervisor = beat.station(supervisor_ref)
        if receiver is None or supervisor is None:
            examples.append(
                {
                    "slot": beat.slot,
                    "reason": "role_holder_without_real_post",
                    "receiver": receiver_ref,
                    "supervisor": supervisor_ref,
                    "unresolved": list(beat.unresolved),
                }
            )
        elif receiver.person_id == supervisor.person_id:
            examples.append(
                {
                    "slot": beat.slot,
                    "reason": "same_person",
                    "receiver": receiver.name,
                    "supervisor": supervisor.name,
                    "locker": receiver.locker_number,
                }
            )
        elif receiver.locker_number == supervisor.locker_number:
            examples.append(
                {
                    "slot": beat.slot,
                    "reason": "same_locker",
                    "receiver": receiver.name,
                    "supervisor": supervisor.name,
                    "locker": receiver.locker_number,
                }
            )
    return examples


# --------------------------------------------------------------------------- #
# Chain evidence
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class PresignedLink:
    """One beat of a pre-signed handover chain (可提前签定整段接班链)."""

    slot: str
    combo: Tuple[str, str]  # (person_ref, person_ref)
    confirmed_at: Mapping[str, str] = field(default_factory=dict)
    handed_over_at: str | None = None
    signed_by: str | None = None
    departed_at: Mapping[str, str] = field(default_factory=dict)
    recorded_at: str | None = None
    withdrawn: bool = False


@dataclass(frozen=True)
class OnsiteLink:
    """One beat arranged from current on-site evidence (每处交界凭当前在场证据)."""

    slot: str
    present: frozenset[str] = frozenset()
    signed_by: str | None = None
    picked_up_by: str | None = None
    recorded_at: str | None = None
    withdrawn: bool = False


@dataclass
class HandoverResult:
    method: str
    ok: bool = False
    combos: List[Dict[str, Any]] = field(default_factory=list)
    violations: List[Dict[str, Any]] = field(default_factory=list)
    handovers: List[Dict[str, Any]] = field(default_factory=list)
    keep_in_locker_slot: str | None = None
    pickup_allowed: bool = False
    pickup_reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "method": self.method,
            "ok": self.ok,
            "combos": self.combos,
            "violations": self.violations,
            "handovers": self.handovers,
            "keep_in_locker_slot": self.keep_in_locker_slot,
            "pickup_allowed": self.pickup_allowed,
            "pickup_reason": self.pickup_reason,
        }


def _category_violation(beat: Beat) -> Dict[str, Any] | None:
    cat = beat.requested_category
    if cat is None:
        return None
    if beat.allowed_categories and cat not in beat.allowed_categories:
        return {
            "slot": beat.slot,
            "code": "category_not_allowed",
            "category": cat,
            "allowed": sorted(beat.allowed_categories),
        }
    return None


def _finish(result: HandoverResult, beats: Sequence[Beat]) -> HandoverResult:
    reached_end = bool(beats) and len(result.combos) == len(beats)
    blocking = [
        v
        for v in result.violations
        if v.get("code")
        in {
            "category_not_allowed",
            "same_person",
            "same_locker",
            "missing_link",
            "no_valid_combo",
            "no_shared_carrier",
            "unknown_position",
            "refuse_offline_unsigned",
            "departed_early",
            "retroactive_backfill",
            "missing_handover_time",
            "missing_final_signature",
            "carrier_not_signed",
            "not_confirmed_from_start",
            "early_withdrawal",
        }
    ]
    if result.keep_in_locker_slot is not None:
        result.pickup_allowed = False
        result.pickup_reason = (
            f"hold item in locker at {result.keep_in_locker_slot!r}; chain incomplete"
        )
    elif not reached_end:
        result.pickup_allowed = False
        result.pickup_reason = "chain incomplete; hold item in locker"
    elif blocking:
        result.pickup_allowed = False
        codes = sorted({v["code"] for v in blocking})
        result.pickup_reason = "blocked: " + ", ".join(codes)
    else:
        result.pickup_allowed = True
        result.pickup_reason = "final beat signed; pickup allowed"
    result.ok = result.pickup_allowed
    return result


def _boundary_index(beats: Sequence[Beat], idx: int) -> str:
    """The beat whose locker keeps the item when boundary ``idx`` fails."""

    return beats[idx - 1].slot if idx > 0 else beats[idx].slot


def evaluate_presigned(
    beats: Sequence[Beat],
    links: Sequence[PresignedLink],
) -> HandoverResult:
    """Evaluate a fully pre-signed chain, including early departures."""

    result = HandoverResult(method="presigned")
    by_slot = {link.slot: link for link in links}
    prev: Tuple[str, str] | None = None

    for idx, beat in enumerate(beats):
        link = by_slot.get(beat.slot)
        if link is None:
            result.violations.append({"slot": beat.slot, "code": "missing_link"})
            result.keep_in_locker_slot = _boundary_index(beats, idx)
            break

        cat_v = _category_violation(beat)
        if cat_v:
            result.violations.append(cat_v)

        pids = tuple(str(p) for p in link.combo)
        if len(set(map(_norm, pids))) < 2:
            result.violations.append({"slot": beat.slot, "code": "same_person"})

        sts = [beat.station(p) for p in pids]
        if any(s is None for s in sts):
            result.violations.append(
                {"slot": beat.slot, "code": "unknown_position", "people": list(pids)}
            )
        else:
            a, b = sts[0], sts[1]  # type: ignore[misc]
            if a.person_id == b.person_id:
                result.violations.append({"slot": beat.slot, "code": "same_person"})
            elif a.locker_number == b.locker_number:
                result.violations.append(
                    {
                        "slot": beat.slot,
                        "code": "same_locker",
                        "people": [a.name, b.name],
                        "locker": a.locker_number,
                    }
                )

        # 各人自开始时确认占用: confirmation must predate the beat start.
        for p in pids:
            confirmed = link.confirmed_at.get(p)
            if confirmed is None or not _le(confirmed, beat.starts_at):
                result.violations.append(
                    {"slot": beat.slot, "code": "not_confirmed_from_start", "person": p}
                )

        # 临时有人离席会让之前的预留无法继续.
        early_departure = False
        for p in pids:
            departed = link.departed_at.get(p)
            if departed is not None and _lt(departed, beat.ends_at):
                early_departure = True
                result.violations.append(
                    {"slot": beat.slot, "code": "departed_early", "person": p}
                )

        # 不能拿事后补名册填早先的空档.
        if link.recorded_at is not None and not _le(link.recorded_at, beat.ends_at):
            result.violations.append(
                {"slot": beat.slot, "code": "retroactive_backfill", "recorded_at": link.recorded_at}
            )

        # 末拍才可领出: no earlier beat may withdraw.
        if link.withdrawn and idx != len(beats) - 1:
            result.violations.append({"slot": beat.slot, "code": "early_withdrawal"})

        result.combos.append(
            {"slot": beat.slot, "people": list(pids), "receiver": pids[0], "supervisor": pids[1]}
        )

        if idx > 0 and prev is not None:
            shared = sorted({_norm(p) for p in pids} & {_norm(p) for p in prev})
            if link.handed_over_at is None:
                result.violations.append(
                    {"slot": beat.slot, "code": "missing_handover_time"}
                )
            if not shared:
                result.violations.append(
                    {
                        "slot": beat.slot,
                        "code": "no_shared_carrier",
                        "from": beats[idx - 1].slot,
                        "to": beat.slot,
                    }
                )
                result.keep_in_locker_slot = _boundary_index(beats, idx)
                break
            carrier = shared[0]
            if link.signed_by is None or _norm(link.signed_by) not in shared:
                result.violations.append(
                    {
                        "slot": beat.slot,
                        "code": "carrier_not_signed",
                        "expected_carrier": carrier,
                    }
                )
            result.handovers.append(
                {
                    "from": beats[idx - 1].slot,
                    "to": beat.slot,
                    "carrier": carrier,
                    "at": link.handed_over_at,
                }
            )

        if early_departure:
            result.keep_in_locker_slot = beat.slot
            break

        prev = pids

    # 末拍真实签领: the final beat must carry a signature from a member present.
    if result.keep_in_locker_slot is None and result.combos:
        last = by_slot.get(beats[-1].slot)
        last_people = {_norm(p) for p in result.combos[-1]["people"]}
        if last is None or last.signed_by is None or _norm(last.signed_by) not in last_people:
            result.violations.append(
                {"slot": beats[-1].slot, "code": "missing_final_signature"}
            )

    return _finish(result, beats)


def evaluate_onsite(
    beats: Sequence[Beat],
    links: Sequence[OnsiteLink],
    *,
    duty_online: bool = True,
) -> HandoverResult:
    """Evaluate an evidence-driven chain arranged boundary by boundary."""

    result = HandoverResult(method="onsite")
    by_slot = {link.slot: link for link in links}
    prev: Tuple[str, ...] | None = None

    for idx, beat in enumerate(beats):
        link = by_slot.get(beat.slot)
        if link is None:
            result.violations.append({"slot": beat.slot, "code": "missing_link"})
            result.keep_in_locker_slot = _boundary_index(beats, idx)
            break

        cat_v = _category_violation(beat)
        if cat_v:
            result.violations.append(cat_v)

        # 值守端不联机而又没拿到该拍签认时要拒发.  This is a *boundary* rule:
        # the first beat opens the case; each handover junction needs a
        # signature when the duty desk cannot be consulted online.
        if not duty_online and idx > 0 and link.signed_by is None:
            result.violations.append({"slot": beat.slot, "code": "refuse_offline_unsigned"})
            result.keep_in_locker_slot = _boundary_index(beats, idx)
            break

        # 事后补名册不能救早先的空档.
        if link.recorded_at is not None and not _le(link.recorded_at, beat.ends_at):
            result.violations.append(
                {"slot": beat.slot, "code": "retroactive_backfill", "recorded_at": link.recorded_at}
            )

        if link.withdrawn and idx != len(beats) - 1:
            result.violations.append({"slot": beat.slot, "code": "early_withdrawal"})

        present_keys = {_norm(p) for p in link.present}
        present_stations = [
            s
            for s in beat.stations
            if _norm(s.person_id) in present_keys or _norm(s.name) in present_keys
        ]
        candidates = [
            (a, b)
            for i, a in enumerate(present_stations)
            for b in present_stations[i + 1 :]
            if _valid_pair(a, b)
        ]

        if idx == 0:
            if not candidates:
                result.violations.append({"slot": beat.slot, "code": "no_valid_combo"})
                result.keep_in_locker_slot = beat.slot
                break
            chosen = candidates[0]
        else:
            prev_keys = {_norm(p) for p in prev or ()}
            overlapping = [
                c
                for c in candidates
                if {_norm(c[0].person_id), _norm(c[1].person_id)} & prev_keys
            ]
            if not overlapping:
                # 全员都换 -> 实物责任中断.
                result.violations.append(
                    {
                        "slot": beat.slot,
                        "code": "no_shared_carrier",
                        "from": beats[idx - 1].slot,
                        "to": beat.slot,
                        "present": sorted(present_keys),
                    }
                )
                result.keep_in_locker_slot = _boundary_index(beats, idx)
                break
            chosen = overlapping[0]

        pids = (chosen[0].person_id, chosen[1].person_id)
        result.combos.append(
            {"slot": beat.slot, "people": list(pids), "receiver": pids[0], "supervisor": pids[1]}
        )

        if idx > 0:
            shared = sorted({_norm(p) for p in pids} & {_norm(p) for p in prev or ()})
            carrier = shared[0]
            if link.signed_by is None or _norm(link.signed_by) not in shared:
                result.violations.append(
                    {
                        "slot": beat.slot,
                        "code": "carrier_not_signed",
                        "expected_carrier": carrier,
                    }
                )
            result.handovers.append(
                {
                    "from": beats[idx - 1].slot,
                    "to": beat.slot,
                    "carrier": carrier,
                    "at": link.recorded_at,
                    "reassigned": True,
                }
            )

        prev = pids

    # 末拍真实签领.
    if result.keep_in_locker_slot is None and result.combos:
        last = by_slot.get(beats[-1].slot)
        last_people = {_norm(p) for p in result.combos[-1]["people"]}
        pickup = last.picked_up_by if last else None
        if pickup is None or _norm(pickup) not in last_people:
            result.violations.append(
                {"slot": beats[-1].slot, "code": "missing_final_signature"}
            )

    return _finish(result, beats)


def both_routes(
    beats: Sequence[Beat],
    *,
    presigned: Sequence[PresignedLink],
    onsite: Sequence[OnsiteLink],
    duty_online: bool = True,
) -> Dict[str, Any]:
    """Run an ordinary case through both routes, from open to signed pickup."""

    pre = evaluate_presigned(beats, presigned)
    on = evaluate_onsite(beats, onsite, duty_online=duty_online)
    return {
        "presigned": pre.to_dict(),
        "onsite": on.to_dict(),
        "both_open_to_signed_pickup": pre.pickup_allowed and on.pickup_allowed,
    }


# --------------------------------------------------------------------------- #
# Parallel cases
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class CaseCarriage:
    """Who accompanies one case across a time window."""

    case_id: str
    carriers: frozenset[str]
    starts_at: str
    ends_at: str


def _windows_overlap(a: CaseCarriage, b: CaseCarriage) -> bool:
    return _lt(a.starts_at, b.ends_at) and _lt(b.starts_at, a.ends_at)


def parallel_case_conflicts(cases: Sequence[CaseCarriage]) -> List[Dict[str, Any]]:
    """一席可经手多次移交，但并行的两案不能指定同一个人随件。"""

    conflicts: List[Dict[str, Any]] = []
    for i, a in enumerate(cases):
        for b in cases[i + 1 :]:
            if a.case_id == b.case_id:
                continue
            if not _windows_overlap(a, b):
                continue
            shared = sorted(a.carriers & b.carriers)
            if shared:
                conflicts.append(
                    {
                        "cases": [a.case_id, b.case_id],
                        "shared_carriers": shared,
                        "reason": "parallel_cases_share_carrier",
                    }
                )
    return conflicts


# --------------------------------------------------------------------------- #
# Seat contention
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class SeatClaim:
    """A claim on one seat during a night."""

    case_id: str
    seat: str
    requested_at: str
    delivered_at: str | None = None
    is_alternate: bool = False


def resolve_seat_contention(
    claims: Sequence[SeatClaim],
    seat: str,
) -> Dict[str, Any]:
    """Split a contested seat into its delivered and not-yet-landed parts.

    The deciding fact is whether an occupation actually *landed*:

    * 已投递处 (landed) belongs to whichever case's occupation was delivered
      first; a real delivery is authoritative and cannot be displaced by a
      later contender or a late alternate.
    * 未落地占用 (reserved but never landed) stays with the earliest primary
      claimant and never converts into a delivered seat.
    * 迟来的候补 (a late alternate) never overrides a delivered occupant; it
      only fills the unlanded slot when no primary claim still holds it.
    """

    here = [c for c in claims if c.seat == seat]
    delivered = sorted(
        (c for c in here if c.delivered_at is not None),
        key=lambda c: (c.delivered_at or "", c.requested_at),
    )
    delivered_owner = delivered[0] if delivered else None

    pending_primary = sorted(
        (c for c in here if c.delivered_at is None and not c.is_alternate),
        key=lambda c: c.requested_at,
    )
    alternates = sorted(
        (c for c in here if c.delivered_at is None and c.is_alternate),
        key=lambda c: c.requested_at,
    )

    not_landed_owner: SeatClaim | None = pending_primary[0] if pending_primary else None

    alternate_grants: List[Dict[str, Any]] = []
    for alt in alternates:
        if delivered_owner is not None:
            granted, reason = False, "seat_already_delivered"
        elif not_landed_owner is None:
            granted, reason = True, "takes_unlanded_slot"
            not_landed_owner = alt
        else:
            granted, reason = False, "queued_behind_pending_claim"
        alternate_grants.append(
            {"case": alt.case_id, "seat_granted": granted, "reason": reason}
        )

    assigned = {
        c.case_id for c in (delivered_owner, not_landed_owner) if c is not None
    }
    for grant in alternate_grants:
        if grant["seat_granted"]:
            assigned.add(grant["case"])

    displaced = [c.case_id for c in here if c.case_id not in assigned]

    return {
        "seat": seat,
        "delivered": {
            "owner": delivered_owner.case_id if delivered_owner else None,
            "at": delivered_owner.delivered_at if delivered_owner else None,
        },
        "not_landed": {
            "owner": not_landed_owner.case_id if not_landed_owner else None,
        },
        "alternates": alternate_grants,
        "displaced": displaced,
    }


# --------------------------------------------------------------------------- #
# Authorization (获准的班长)
# --------------------------------------------------------------------------- #


class LeaderRoster:
    """On-disk allow-list of approved shift leaders.

    Only names in this list may use the handover drill queries; ordinary duty
    lookup keeps using :class:`QueryEndpoint` unchanged.
    """

    FILENAME = "authorized_leaders.json"

    def __init__(self, root: str | os.PathLike[str]):
        self.root = Path(root)
        self.path = self.root / self.FILENAME

    def _load(self) -> List[str]:
        if not self.path.exists():
            return []
        data = json.loads(self.path.read_text(encoding="utf-8"))
        return list(data.get("leaders", []))

    def _save(self, leaders: Iterable[str]) -> List[str]:
        ordered = sorted({str(x) for x in leaders})
        self.root.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(
            json.dumps({"leaders": ordered}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, self.path)
        return ordered

    def leaders(self) -> List[str]:
        return self._load()

    def authorize(self, person: str) -> List[str]:
        return self._save(self._load() + [person])

    def revoke(self, person: str) -> List[str]:
        return self._save([p for p in self._load() if p != person])

    def is_authorized(self, requester: str) -> bool:
        return str(requester) in self._load()

    def require(self, requester: str) -> None:
        if not self.is_authorized(requester):
            raise AuthorizationError(
                f"{requester!r} is not an approved shift leader (获准的班长)"
            )


class HandoverQuery:
    """Gated read surface for the handover drill.

    Ordinary duty lookup is *not* here: it continues to use
    :meth:`QueryEndpoint.duty_roster` / :meth:`QueryEndpoint.person` through the
    existing query entry point.
    """

    def __init__(
        self,
        root: str | os.PathLike[str],
        *,
        endpoint: QueryEndpoint | None = None,
    ):
        self.root = Path(root)
        self.endpoint = endpoint or QueryEndpoint(self.root)
        self.leaders = LeaderRoster(self.root)

    def recovered_posts(self, date: str) -> PostIndex:
        """Resolve real posts only from a successfully recovered duty pair."""

        return build_post_index(self.endpoint.duty_roster(date))

    def receivers(
        self,
        requester: str,
        date: str,
        plan: VenuePlan,
        *,
        requested_categories: Mapping[str, str] | None = None,
        claimed_roles: Mapping[str, Sequence[Tuple[str, str]]] | None = None,
    ) -> Dict[str, Any]:
        self.leaders.require(requester)
        posts = self.recovered_posts(date)
        beats = build_beats(
            plan,
            posts,
            requested_categories=requested_categories,
            claimed_roles=claimed_roles,
        )
        return {
            "venue": plan.venue,
            "date": date,
            "receivers_by_slot": receivers_by_slot(beats),
            "equivalent_role_examples": equivalent_role_examples(beats),
        }
