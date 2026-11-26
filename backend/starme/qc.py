"""Video QC per episode (QC console review 19/11/2026, Requirements 1, 3, 6, 7, 17, 18).

The QC item is one episode. Reviewers take episodes in request order through a
claim: one active claim per episode, released by a decision, by "Release
claim", by a QC lead, or by 30 minutes with no activity. Every claim and
decision is a conditional UPDATE, so two reviewers can never hold or decide the
same episode, and a decision from someone whose claim has ended saves nothing.

The 12 hour clock runs from the episode's request time and never pauses.
"""

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session, selectinload

from starme.catalogue import SYNTHETIC_SHELLS
from starme.config import Settings, get_settings
from starme.database import get_session
from starme.delivery import signed_url
from starme.jobs import enqueue_full_render
from starme.models import AuditEvent, OpsUser, Order, QcDecision, QcEpisode, RenderJob
from starme.ops_auth import current_user, require
from starme.schemas import JobState
from starme.services import (
    QC_CANCELLED,
    QC_RENDERING,
    QC_REVIEW,
    QC_SIGNED_OFF,
    audit,
    settle_order,
)

SessionDep = Annotated[Session, Depends(get_session)]
SettingsDep = Annotated[Settings, Depends(get_settings)]
ReviewerDep = Annotated[OpsUser, require("admin", "lead", "reviewer")]
LeadDep = Annotated[OpsUser, require("admin", "lead")]
UserDep = Annotated[OpsUser, Depends(current_user)]

router = APIRouter(prefix="/api/qc")

PROMISE = timedelta(hours=12)
IDLE = timedelta(minutes=30)
#: Worded as the acceptable condition; each is marked Pass or Fail (Requirement 7).
CHECKS = [
    "Face looks like the user, not the original actor",
    "Expression, blinks and lip movement match the original",
    "Close-ups and side profiles match the user",
    "Original beard, earring and clothes are gone",
    "Other people, room, light and camera unchanged",
    "No subtitles, captions or stray text",
    "Audio in sync, no frozen or jumping frames",
    "Nothing offensive or off-brand",
]
CANCEL_REASONS = [
    "Source episode problem",
    "Render provider outage",
    "Legal or safety hold",
    "Other",
]
RENDER_TYPES = {
    "FIRST_RENDER": "First render",
    "FREE_RERENDER": "Free re-render",
    "SUPPORT_RERENDER": "Support re-render",
}
# ponytail: card copy drafted by Engineering; Product signs off the wording.
CANCEL_COPY = {
    "Source episode problem": "There was a problem with the original episode, so we could not "
    "make yours.",
    "Render provider outage": "Our video service was down, so we could not make your episode.",
    "Legal or safety hold": "We could not make this episode with your photo.",
    "Other": "Something went wrong on our side, so we could not make your episode.",
}
#: The cancel table: what goes back to the user, by how the render started.
CANCEL_RETURNS: dict[str, Literal["SLOT", "FREE_RERENDER"] | None] = {
    "FIRST_RENDER": "SLOT",
    "FREE_RERENDER": "FREE_RERENDER",
    "SUPPORT_RERENDER": None,
}
RETURN_COPY = {
    "SLOT": " Your slot is back, so you can try again.",
    "FREE_RERENDER": " Your free re-render is back, so you can ask again.",
    None: " Our support team will contact you.",
}


def needs_you_card(episode: QcEpisode) -> dict[str, object] | None:
    """The App's Needs you card for a cancelled episode, from its latest
    Cancel decision and how the render started. None unless cancelled."""
    if episode.status != QC_CANCELLED:
        return None
    cancel = max(
        (d for d in episode.decisions if d.decision == "CANCEL"),
        key=lambda d: d.rendition,
        default=None,
    )
    reason = cancel.cancel_reason if cancel and cancel.cancel_reason else "Other"
    returned = CANCEL_RETURNS.get(episode.render_type, "SLOT")
    return {
        "title": f"Episode {episode.episode_number} could not be made",
        "body": CANCEL_COPY.get(reason, CANCEL_COPY["Other"]) + RETURN_COPY[returned],
        "returned": returned,
        "action": "CONTACT_SUPPORT" if returned is None else "TRY_AGAIN",
    }


DECISION_EVENTS = {"SIGN_OFF": "qc.signed_off", "ITERATE": "qc.iterated", "CANCEL": "qc.cancelled"}


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _iso(value: datetime | None) -> str | None:
    value = _aware(value)
    return value.isoformat() if value else None


def is_lead(user: OpsUser) -> bool:
    return user.role in ("admin", "lead")


def band(request_time: datetime, now: datetime) -> str:
    """none (4h or more left), amber (under 4h), red (under 2h), breached (0 or less)."""
    left = _aware(request_time) + PROMISE - now  # type: ignore[operator]
    if left <= timedelta(0):
        return "breached"
    if left < timedelta(hours=2):
        return "red"
    if left < timedelta(hours=4):
        return "amber"
    return "none"


def active_claim(episode: QcEpisode, now: datetime) -> str | None:
    last = _aware(episode.last_activity_at)
    if episode.claimed_by and last and last > now - IDLE:
        return episode.claimed_by
    return None


def _claimable(now: datetime):  # type: ignore[no-untyped-def]
    """Claim eligible: latest rendition in Review, undecided, no active claim."""
    return (
        QcEpisode.status == QC_REVIEW,
        or_(QcEpisode.claimed_by.is_(None), QcEpisode.last_activity_at <= now - IDLE),
    )


def _earliest(session: Session, now: datetime, include_test: bool) -> QcEpisode | None:
    q = (
        select(QcEpisode)
        .join(QcEpisode.order)
        .where(*_claimable(now))
        .order_by(QcEpisode.request_time, QcEpisode.episode_number, QcEpisode.id)
        .limit(1)
    )
    if not include_test:
        q = q.where(Order.is_test.is_(False))
    return session.scalar(q)


def _episode(session: Session, episode_id: str) -> QcEpisode:
    episode = session.scalar(
        select(QcEpisode)
        .where(QcEpisode.id == episode_id)
        .options(
            selectinload(QcEpisode.order).selectinload(Order.consent),
            selectinload(QcEpisode.renditions),
            selectinload(QcEpisode.decisions),
        )
    )
    if episode is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Episode not found")
    return episode


def _claim(session: Session, episode: QcEpisode, who: str, now: datetime, actor: str) -> bool:
    """Atomic: succeeds only if nobody holds an active claim right now."""
    previous = episode.claimed_by
    done = session.execute(
        update(QcEpisode)
        .where(QcEpisode.id == episode.id, *_claimable(now))
        .values(claimed_by=who, claimed_at=now, last_activity_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount
    if done != 1:
        session.rollback()
        return False
    if previous:
        audit(
            session,
            "qc.claim_released",
            "system",
            "episode",
            episode.id,
            {"from": previous, "reason": "30 minutes with no activity"},
            actor_type="system",
        )
    audit(session, "qc.claimed", actor, "episode", episode.id, {"by": who}, actor_type="ops")
    session.commit()
    return True


def _shell_title(shell_id: str) -> str:
    shell = next((s for s in SYNTHETIC_SHELLS if s.id == shell_id), None)
    return getattr(shell, "title", None) or shell_id


def row(
    episode: QcEpisode, now: datetime, selfies: dict[str, str] | None = None
) -> dict[str, object]:
    order = episode.order
    return {
        "id": episode.id,
        "order_id": order.id,
        "name": order.consent.typed_name if order.consent else order.tester_reference,
        "user": order.tester_reference,
        "image": (selfies or {}).get(order.tester_reference),
        "show": _shell_title(order.shell_id),
        "shell_id": order.shell_id,
        "episode": episode.episode_number,
        "role": order.role_id,
        "render_type": RENDER_TYPES.get(episode.render_type, episode.render_type),
        "rendition": episode.rendition,
        "scores": None,  # Requirement 4, Phase 2: shown as "Scores missing"
        "status": episode.status,
        "request_time": _iso(episode.request_time),
        "deadline": _iso(_aware(episode.request_time) + PROMISE),  # type: ignore[operator]
        "band": band(episode.request_time, now)
        if episode.status in (QC_REVIEW, QC_RENDERING)
        else None,
        "claimed_by": active_claim(episode, now),
        "is_test": order.is_test,
        "decided_at": _iso(episode.decided_at),
    }


@router.get("")
def queue(
    session: SessionDep,
    test: bool = False,
) -> dict[str, object]:
    """Review now (request order) and episodes re-rendering after Iterate."""
    from starme.ops import _latest_selfies

    now = datetime.now(UTC)
    q = (
        select(QcEpisode)
        .join(QcEpisode.order)
        .where(QcEpisode.status.in_([QC_REVIEW, QC_RENDERING]))
        .options(selectinload(QcEpisode.order).selectinload(Order.consent))
        .order_by(QcEpisode.request_time, QcEpisode.episode_number, QcEpisode.id)
    )
    if not test:
        q = q.where(Order.is_test.is_(False))
    episodes = session.scalars(q).all()
    selfies = _latest_selfies(session, {e.order.tester_reference for e in episodes})
    first = _earliest(session, now, test)
    rows = [row(e, now, selfies) for e in episodes]
    for r in rows:
        r["next"] = first is not None and r["id"] == first.id
    return {
        "review": [r for r in rows if r["status"] == QC_REVIEW],
        "rendering": [r for r in rows if r["status"] == QC_RENDERING],
        "checks": CHECKS,
        "cancel_reasons": CANCEL_REASONS,
    }


@router.get("/history")
def history(
    session: SessionDep,
    decision: Literal["SIGN_OFF", "ITERATE", "CANCEL"] = "SIGN_OFF",
    test: bool = False,
    limit: int = Query(200, ge=1, le=1000),
) -> list[dict[str, object]]:
    q = (
        select(QcDecision)
        .join(QcDecision.episode)
        .join(QcEpisode.order)
        .where(QcDecision.decision == decision)
        .options(
            selectinload(QcDecision.episode)
            .selectinload(QcEpisode.order)
            .selectinload(Order.consent)
        )
        .order_by(QcDecision.created_at.desc())
        .limit(limit)
    )
    if not test:
        q = q.where(Order.is_test.is_(False))
    now = datetime.now(UTC)
    return [
        {
            **row(d.episode, now),
            "rendition": d.rendition,
            "reviewer": d.reviewer,
            "decided_at": _iso(d.created_at),
            "note": d.note,
            "cancel_reason": d.cancel_reason,
            "failed": [
                CHECKS[i] for i, v in enumerate(json.loads(d.checklist_json)) if v == "fail"
            ],
        }
        for d in session.scalars(q)
    ]


class NextBody(BaseModel):
    test: bool = False


@router.post("/next")
def next_item(body: NextBody, session: SessionDep, user: ReviewerDep) -> dict[str, object]:
    """Claim and open the claim eligible episode with the earliest request time."""
    for _ in range(20):  # each loser of a race simply takes the next one
        now = datetime.now(UTC)
        episode = _earliest(session, now, body.test)
        if episode is None:
            return {"id": None, "message": "No item waiting"}
        if _claim(session, episode, user.email, now, user.email):
            return {"id": episode.id}
    raise HTTPException(status.HTTP_409_CONFLICT, "The queue is busy, try again")


# Not delivered yet (CineIQ): every episode is missing these until they are.
MISSING_PROVENANCE = ["Scores missing", "Provenance missing"]


def _lock(episode: QcEpisode, settings: Settings) -> str | None:
    """First failed or missing condition for Sign off (Requirement 6), or None.
    Consent, face reference and the AI label always lock. Scores, C2PA and
    watermark lock only with qa_score_gate on (public launch)."""
    from starme.ops import _render_images

    if episode.order.consent is None or episode.order.consent.revoked_at is not None:
        return "Consent withdrawn"
    if "sheet" not in _render_images(episode.order, settings):
        return "Face reference missing"
    current = next((r for r in episode.renditions if r.number == episode.rendition), None)
    if current is None or not current.ai_label:
        return "AI label missing"
    if settings.qa_score_gate:
        return MISSING_PROVENANCE[0]
    return None


@router.get("/episode/{episode_id}")
def detail(
    episode_id: str, session: SessionDep, settings: SettingsDep, user: UserDep
) -> dict[str, object]:
    from starme.ops import video

    now = datetime.now(UTC)
    episode = _episode(session, episode_id)
    holder = active_claim(episode, now)
    mine = holder == user.email
    first = _earliest(session, now, include_test=episode.order.is_test)
    eligible = episode.status == QC_REVIEW and holder is None
    in_turn = first is not None and first.id == episode.id
    take_first = None
    if eligible and not in_turn and first is not None:
        take_first = row(first, now)
    ttl = settings.signed_url_ttl_seconds
    decisions = {d.rendition: d for d in episode.decisions}
    return {
        **row(episode, now),
        "order": video(episode.order.id, session, settings),
        "mine": mine,
        "can_claim": eligible and (in_turn or is_lead(user)) and user.role != "viewer",
        "take_first": take_first,
        "is_lead": is_lead(user),
        "lock": _lock(episode, settings),
        # Shown in red; they lock Sign off only once qa_score_gate is on.
        "warnings": MISSING_PROVENANCE,
        "checks": CHECKS,
        "cancel_reasons": CANCEL_REASONS,
        "renditions": [
            {
                "number": r.number,
                "url": signed_url(r.object_key, "stream", ttl, settings),
                "entered_review_at": _iso(r.entered_review_at),
                "decision": _decision_out(decisions.get(r.number)),
            }
            for r in sorted(episode.renditions, key=lambda r: r.number, reverse=True)
        ],
    }


def _decision_out(d: QcDecision | None) -> dict[str, object] | None:
    if d is None:
        return None
    return {
        "decision": d.decision,
        "reviewer": d.reviewer,
        "at": _iso(d.created_at),
        "checklist": json.loads(d.checklist_json),
        "fix": d.fix,
        "cancel_reason": d.cancel_reason,
        "note": d.note,
        "pins": json.loads(d.pins_json),
    }


@router.post("/episode/{episode_id}/claim")
def claim(episode_id: str, session: SessionDep, user: ReviewerDep) -> dict[str, object]:
    """Claim and review. Reviewers may take only the earliest claim eligible
    episode; a QC lead may take any, and that is recorded as out of order."""
    now = datetime.now(UTC)
    episode = _episode(session, episode_id)
    first = _earliest(session, now, include_test=episode.order.is_test)
    out_of_order = first is None or first.id != episode.id
    if out_of_order and not is_lead(user):
        raise HTTPException(status.HTTP_409_CONFLICT, "Take the earliest episode first")
    if out_of_order:
        audit(session, "qc.out_of_order", user.email, "episode", episode.id, actor_type="ops")
    if not _claim(session, episode, user.email, now, user.email):
        raise HTTPException(status.HTTP_409_CONFLICT, "Someone else has this episode")
    return {"id": episode.id}


def _release(session: Session, episode: QcEpisode, actor: str, reason: str) -> None:
    holder = episode.claimed_by
    episode.claimed_by = episode.claimed_at = episode.last_activity_at = None
    audit(
        session,
        "qc.claim_released",
        actor,
        "episode",
        episode.id,
        {"from": holder, "reason": reason},
        actor_type="ops",
    )


@router.post("/episode/{episode_id}/release")
def release(episode_id: str, session: SessionDep, user: ReviewerDep) -> dict[str, object]:
    now = datetime.now(UTC)
    episode = _episode(session, episode_id)
    holder = active_claim(episode, now)
    if holder is None:
        return {"id": episode.id}
    if holder != user.email and not is_lead(user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the reviewer or a QC lead can release")
    _release(session, episode, user.email, "Released by " + user.email)
    session.commit()
    return {"id": episode.id}


@router.post("/episode/{episode_id}/activity")
def activity(episode_id: str, session: SessionDep, user: ReviewerDep) -> dict[str, object]:
    """Playing, seeking, ticking or typing keeps the claim alive."""
    now = datetime.now(UTC)
    done = session.execute(
        update(QcEpisode)
        .where(
            QcEpisode.id == episode_id,
            QcEpisode.claimed_by == user.email,
            QcEpisode.last_activity_at > now - IDLE,
        )
        .values(last_activity_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount
    session.commit()
    if done != 1:
        raise HTTPException(status.HTTP_409_CONFLICT, "Your claim has ended")
    return {"ok": True}


class Reassign(BaseModel):
    to: str = Field(min_length=3, max_length=255)


@router.post("/episode/{episode_id}/reassign")
def reassign(
    episode_id: str, body: Reassign, session: SessionDep, lead: LeadDep
) -> dict[str, object]:
    now = datetime.now(UTC)
    episode = _episode(session, episode_id)
    if episode.status != QC_REVIEW:
        raise HTTPException(status.HTTP_409_CONFLICT, "Only an episode in Review can be assigned")
    target = session.scalar(
        select(OpsUser).where(
            OpsUser.email == body.to.strip().lower(), OpsUser.disabled_at.is_(None)
        )
    )
    if target is None or target.role == "viewer":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "No active reviewer with that email")
    previous = active_claim(episode, now)
    episode.claimed_by, episode.claimed_at, episode.last_activity_at = target.email, now, now
    audit(
        session,
        "qc.reassigned",
        lead.email,
        "episode",
        episode.id,
        {"from": previous, "to": target.email},
        actor_type="ops",
    )
    session.commit()
    return {"id": episode.id}


class Pin(BaseModel):
    at: str = Field(pattern=r"^\d{1,3}:[0-5]\d$")
    text: str = Field(min_length=1, max_length=300)


class DecisionBody(BaseModel):
    decision: Literal["SIGN_OFF", "ITERATE", "CANCEL"]
    rendition: int
    checklist: list[Literal["pass", "fail"]] = Field(min_length=8, max_length=8)
    fix: Literal["EPISODE"] | None = None
    cancel_reason: str | None = None
    note: str = Field(default="", max_length=1000)
    pins: list[Pin] = Field(default_factory=list, max_length=50)


@router.post("/episode/{episode_id}/decision")
def decide(
    episode_id: str,
    body: DecisionBody,
    session: SessionDep,
    settings: SettingsDep,
    user: ReviewerDep,
) -> dict[str, object]:
    now = datetime.now(UTC)
    episode = _episode(session, episode_id)
    fails = body.checklist.count("fail")
    if body.decision == "SIGN_OFF":
        if fails:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "Mark all 8 checks Pass")
        locked = _lock(episode, settings)
        if locked:
            if locked == "Consent withdrawn":
                audit(
                    session,
                    "qc.sign_off_refused",
                    user.email,
                    "episode",
                    episode.id,
                    {"outcome": "consent_withdrawn"},
                    actor_type="ops",
                )
                session.commit()
            raise HTTPException(status.HTTP_409_CONFLICT, locked)
    elif body.decision == "ITERATE":
        if not fails:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, "Mark at least one check Fail"
            )
    else:
        if body.cancel_reason not in CANCEL_REASONS or not body.note.strip():
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, "Cancel needs a reason and a note"
            )
    new_status = {"SIGN_OFF": QC_SIGNED_OFF, "ITERATE": QC_RENDERING, "CANCEL": QC_CANCELLED}
    done = session.execute(
        update(QcEpisode)
        .where(
            QcEpisode.id == episode.id,
            QcEpisode.status == QC_REVIEW,
            QcEpisode.rendition == body.rendition,
            QcEpisode.claimed_by == user.email,
            QcEpisode.last_activity_at > now - IDLE,
        )
        .values(
            status=new_status[body.decision],
            decided_at=now,
            claimed_by=None,
            claimed_at=None,
            last_activity_at=None,
        )
        .execution_options(synchronize_session=False)
    ).rowcount
    if done != 1:
        session.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Your claim on this episode has ended; nothing was saved"
        )
    record = QcDecision(
        qc_episode_id=episode.id,
        rendition=body.rendition,
        decision=body.decision,
        reviewer=user.email,
        checklist_json=json.dumps(body.checklist),
        fix=body.fix or ("EPISODE" if body.decision == "ITERATE" else None),
        cancel_reason=body.cancel_reason if body.decision == "CANCEL" else None,
        note=body.note.strip(),
        pins_json=json.dumps([p.model_dump() for p in body.pins]),
    )
    session.add(record)
    payload: dict[str, object] = {
        "rendition": body.rendition,
        "checklist": dict(zip(CHECKS, body.checklist, strict=True)),
        "note": record.note,
        "pins": [p.model_dump() for p in body.pins],
    }
    if body.decision == "ITERATE":
        payload["fix"] = "Re-run whole episode"
        payload["reasons"] = [c for c, v in zip(CHECKS, body.checklist, strict=True) if v == "fail"]
    if body.decision == "CANCEL":
        payload["reason"] = body.cancel_reason
        payload["code"] = "operator_cancelled"
        # Backend's cancel table (Product, 24/11/2026 answer 7). The card and
        # chip are served on the order; the balance and push live with Fast TV.
        returned = CANCEL_RETURNS.get(episode.render_type, "SLOT")
        payload["user_outcome"] = {
            "card": "written",
            "chip": "CANCELLED",
            "returned": returned or "nothing (support re-render)",
            "balance": "owed: no balance service connected yet" if returned else "unchanged",
            "push": "not sent: Fast TV push stack not connected",
        }
    audit(
        session,
        DECISION_EVENTS[body.decision],
        user.email,
        "episode",
        episode.id,
        payload,
        actor_type="ops",
    )
    audit(
        session,
        "qc.claim_released",
        user.email,
        "episode",
        episode.id,
        {"from": user.email, "reason": "decision saved"},
        actor_type="ops",
    )
    job = None
    if body.decision == "ITERATE":
        queued = session.scalar(
            select(RenderJob).where(
                RenderJob.order_id == episode.order_id,
                RenderJob.kind == "FULL_RENDER",
                RenderJob.status == JobState.QUEUED,
            )
        )
        if queued is None:
            job = RenderJob(
                order_id=episode.order_id, kind="FULL_RENDER", status=JobState.QUEUED, priority=5
            )
            session.add(job)
    session.flush()
    session.expire_all()  # the conditional UPDATE bypassed the loaded objects
    settle_order(session, _episode(session, episode_id).order, user.email)
    session.commit()
    if job is not None:
        enqueue_full_render(job.id)
    session.expire_all()
    return detail(episode_id, session, settings, user)


class SupportRerender(BaseModel):
    ticket_id: str = Field(min_length=1, max_length=100)
    #: When Support accepted the ticket: the 12 hour clock starts here.
    accepted_at: datetime


@router.post("/episode/{episode_id}/support-rerender")
def support_rerender(
    episode_id: str,
    body: SupportRerender,
    session: SessionDep,
    settings: SettingsDep,
    user: Annotated[OpsUser, require("admin")],
) -> dict[str, object]:
    """Engineering starts a support re-render from a Support ticket (Product,
    24/11/2026 answer 11). One paid full render of this episode; it comes
    back to Review as the next rendition with the clock from acceptance."""
    now = datetime.now(UTC)
    accepted = body.accepted_at if body.accepted_at.tzinfo else body.accepted_at.replace(tzinfo=UTC)
    if accepted > now + timedelta(minutes=5):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "Acceptance time is in the future"
        )
    episode = _episode(session, episode_id)
    # Atomic, so a double click cannot queue two paid renders.
    started = session.execute(
        update(QcEpisode)
        .where(
            QcEpisode.id == episode.id,
            QcEpisode.status.in_([QC_SIGNED_OFF, QC_CANCELLED]),
        )
        .values(
            status=QC_RENDERING,
            render_type="SUPPORT_RERENDER",
            request_time=accepted,
            decided_at=None,
            claimed_by=None,
            claimed_at=None,
            last_activity_at=None,
        )
        .execution_options(synchronize_session=False)
    ).rowcount
    if started != 1:
        session.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Only a signed off or cancelled episode can be re-rendered"
        )
    audit(
        session,
        "qc.support_rerender",
        user.email,
        "episode",
        episode.id,
        {"ticket": body.ticket_id, "accepted_at": accepted.isoformat()},
        actor_type="ops",
    )
    queued = session.scalar(
        select(RenderJob).where(
            RenderJob.order_id == episode.order_id,
            RenderJob.kind == "FULL_RENDER",
            RenderJob.status == JobState.QUEUED,
        )
    )
    job = None
    if queued is None:
        job = RenderJob(
            order_id=episode.order_id, kind="FULL_RENDER", status=JobState.QUEUED, priority=5
        )
        session.add(job)
    session.flush()
    session.expire_all()
    settle_order(session, _episode(session, episode_id).order, user.email)
    session.commit()
    if job is not None:
        enqueue_full_render(job.id)
    session.expire_all()
    return detail(episode_id, session, settings, user)


@router.get("/alerts")
def alerts(session: SessionDep, user: UserDep) -> list[dict[str, object]]:
    """Red and breached episodes, for the banner every QC lead sees."""
    if not is_lead(user):
        return []
    now = datetime.now(UTC)
    episodes = session.scalars(
        select(QcEpisode)
        .join(QcEpisode.order)
        .where(
            QcEpisode.status.in_([QC_REVIEW, QC_RENDERING]),
            QcEpisode.request_time < now - PROMISE + timedelta(hours=2),  # red or breached
            Order.is_test.is_(False),
        )
        .options(selectinload(QcEpisode.order).selectinload(Order.consent))
        .order_by(QcEpisode.request_time)
    ).all()
    return [row(e, now) for e in episodes]


def audit_csv(session: Session, order: Order) -> Response:
    """Every event for the order and its episodes, oldest first (Requirement 17)."""
    refs = [order.id, *(e.id for e in order.qc_episodes)]
    events = session.scalars(
        select(AuditEvent)
        .where(AuditEvent.subject_reference.in_(refs))
        .order_by(AuditEvent.occurred_at, AuditEvent.id)
    )
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(
        ["when_utc", "event", "actor_type", "actor", "subject", "subject_id", "details"]
    )
    for e in events:
        writer.writerow(
            [
                _iso(e.occurred_at),
                e.event_type,
                e.actor_type,
                e.actor_reference,
                e.subject_type,
                e.subject_reference,
                e.payload_json,
            ]
        )
    return Response(
        out.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="audit-{order.id}.csv"'},
    )
