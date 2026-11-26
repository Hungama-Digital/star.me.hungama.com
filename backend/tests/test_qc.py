"""QC per episode, against the acceptance criteria of the 19/11/2026 QC console
review (Requirements 1, 3, 6, 7, 17 and 18)."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from starme.config import get_settings
from starme.database import SessionLocal
from starme.models import Order, QcEpisode
from starme.qc import band
from tests.test_ops import (
    OFFICE,
    client,
    member,
    rendered_order,
    reviewer,  # noqa: F401 - autouse: signed in as a QC reviewer
    sign_in,
)
from tests.test_workflow import authenticated_headers

PASS = ["pass"] * 8
ONE_FAIL = ["fail"] + ["pass"] * 7


@pytest.fixture(autouse=True)
def gate_and_sheet(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """QC gate on, and every order has a character sheet on record."""
    monkeypatch.setattr(get_settings(), "video_qc_gate", True)
    sheet = tmp_path / "sheet.png"
    sheet.write_bytes(b"S")
    monkeypatch.setattr("starme.ops._render_images", lambda order, settings: {"sheet": sheet})
    # Stub renders carry no burned-in label; treat them as labelled here and
    # cover the unlabelled case in its own test.
    import starme.services as services

    real_enter = services.enter_review
    monkeypatch.setattr(
        services,
        "enter_review",
        lambda session, order, outputs, ai_label=False: real_enter(session, order, outputs, True),
    )


def episodes_of(order_id: str) -> list[dict[str, object]]:
    return client.get(f"/ops/api/video/{order_id}", headers=OFFICE).json()["qc_episodes"]


def set_request_time(episode_id: str, hours_ago: float) -> None:
    with SessionLocal() as session:
        episode = session.get(QcEpisode, episode_id)
        assert episode is not None
        episode.request_time = datetime.now(UTC) - timedelta(hours=hours_ago)
        session.commit()


def claim_next() -> str:
    got = client.post("/ops/api/qc/next", headers=OFFICE, json={}).json()
    assert got["id"], got
    return got["id"]


def decide(episode_id: str, decision: str, checklist=PASS, **extra):  # type: ignore[no-untyped-def]
    rendition = client.get(f"/ops/api/qc/episode/{episode_id}", headers=OFFICE).json()["rendition"]
    return client.post(
        f"/ops/api/qc/episode/{episode_id}/decision",
        headers=OFFICE,
        json={"decision": decision, "rendition": rendition, "checklist": checklist, **extra},
    )


def test_each_episode_is_its_own_qc_item_and_only_signed_off_ones_reach_the_user() -> None:
    headers = authenticated_headers()
    order_id = rendered_order(headers)
    eps = episodes_of(order_id)
    assert [(e["number"], e["status"], e["rendition"]) for e in eps] == [
        (1, "REVIEW", 1),
        (2, "REVIEW", 1),
        (3, "REVIEW", 1),
    ]
    held = client.get(f"/v1/orders/{order_id}", headers=headers).json()
    assert held["status"] == "FULL_RENDERING" and held["episodes"] == []

    ep1, ep2, ep3 = (e["id"] for e in eps)
    assert claim_next() == ep1
    assert decide(ep1, "SIGN_OFF").status_code == 200
    assert claim_next() == ep2
    iterated = decide(
        ep2,
        "ITERATE",
        ONE_FAIL,
        note="earring still there",
        pins=[{"at": "00:42", "text": "earring"}],
    )
    assert iterated.status_code == 200
    # Inline queue: only episode 2 re-rendered, as rendition 2, back in Review.
    after = {e["number"]: e for e in episodes_of(order_id)}
    assert after[1]["status"] == "SIGNED_OFF"
    assert (after[2]["status"], after[2]["rendition"]) == ("REVIEW", 2)
    assert after[2]["request_time"] == eps[1]["request_time"]  # the clock never moves
    assert after[3]["rendition"] == 1

    app = client.get(f"/v1/orders/{order_id}", headers=headers).json()
    assert [e["episode_number"] for e in app["episodes"]] == [1]

    ep2_page = client.get(f"/ops/api/qc/episode/{ep2}", headers=OFFICE).json()
    assert [r["number"] for r in ep2_page["renditions"]] == [2, 1]  # earlier one kept
    saved = ep2_page["renditions"][1]["decision"]
    assert saved["decision"] == "ITERATE" and saved["reviewer"] == "qc@hungama.com"
    assert saved["checklist"] == ONE_FAIL and saved["pins"] == [{"at": "00:42", "text": "earring"}]

    for _ in range(2):
        assert decide(claim_next(), "SIGN_OFF").status_code == 200
    done = client.get(f"/v1/orders/{order_id}", headers=headers).json()
    assert done["status"] == "READY" and len(done["episodes"]) == 3
    assert ep3 in {r["id"] for r in client.get("/ops/api/qc-completed", headers=OFFICE).json()}


def test_decision_rules_and_sign_off_locks(monkeypatch: pytest.MonkeyPatch) -> None:
    order_id = rendered_order(authenticated_headers())
    episode = claim_next()
    assert decide(episode, "SIGN_OFF", ONE_FAIL).json()["detail"] == "Mark all 8 checks Pass"
    assert decide(episode, "ITERATE", PASS).json()["detail"] == "Mark at least one check Fail"
    assert decide(episode, "CANCEL", PASS, cancel_reason="Other").status_code == 422
    assert decide(episode, "CANCEL", PASS, note="why").status_code == 422
    assert decide(episode, "REJECT").status_code == 422  # no Reject any more

    monkeypatch.setattr("starme.ops._render_images", lambda order, settings: {})
    page = client.get(f"/ops/api/qc/episode/{episode}", headers=OFFICE).json()
    assert page["lock"] == "Face reference missing"
    assert decide(episode, "SIGN_OFF").json()["detail"] == "Face reference missing"

    with SessionLocal() as session:
        order = session.get(Order, order_id)
        assert order is not None
        order.consent.revoked_at = datetime.now(UTC)
        session.commit()
    assert decide(episode, "SIGN_OFF").json()["detail"] == "Consent withdrawn"
    audit = client.get(f"/ops/api/video/{order_id}", headers=OFFICE).json()["audit"]
    assert any(a["payload"].get("outcome") == "consent_withdrawn" for a in audit)


def test_cancel_needs_a_reason_and_cancelling_everything_cancels_the_order() -> None:
    headers = authenticated_headers()
    order_id = rendered_order(headers)
    for _ in range(3):
        got = decide(claim_next(), "CANCEL", cancel_reason="Render provider outage", note="outage")
        assert got.status_code == 200
    assert client.get(f"/v1/orders/{order_id}", headers=headers).json()["status"] == "CANCELED"
    cancelled = client.get("/ops/api/qc/history?decision=CANCEL", headers=OFFICE).json()
    assert {r["cancel_reason"] for r in cancelled} == {"Render provider outage"}


def test_request_order_is_enforced_at_the_claim() -> None:
    rendered_order(authenticated_headers())
    first, second, _ = (
        e["id"]
        for e in episodes_of(
            client.get("/ops/api/qc", headers=OFFICE).json()["review"][0]["order_id"]
        )
    )
    set_request_time(first, 1)
    set_request_time(second, 0.5)
    later = client.get(f"/ops/api/qc/episode/{second}", headers=OFFICE).json()
    assert later["can_claim"] is False and later["take_first"]["id"] == first
    assert client.post(f"/ops/api/qc/episode/{second}/claim", headers=OFFICE).status_code == 409
    assert client.post(f"/ops/api/qc/episode/{first}/claim", headers=OFFICE).status_code == 200


def test_one_claim_per_episode_and_stale_decisions_are_refused() -> None:
    order_id = rendered_order(authenticated_headers())
    ep1, ep2, _ = (e["id"] for e in episodes_of(order_id))
    assert claim_next() == ep1  # reviewer A

    member("b@hungama.com", "reviewer")
    assert sign_in("b@hungama.com") == 200
    page = client.get(f"/ops/api/qc/episode/{ep1}", headers=OFFICE).json()
    assert page["claimed_by"] == "qc@hungama.com" and page["mine"] is False
    assert decide(ep1, "SIGN_OFF").status_code == 409  # B never held it
    assert claim_next() == ep2  # B gets the next one, not A's
    assert (
        client.post(
            f"/ops/api/qc/episode/{ep1}/reassign", headers=OFFICE, json={"to": "b@hungama.com"}
        ).status_code
        == 403
    )

    member("lead@hungama.com", "lead")
    assert sign_in("lead@hungama.com") == 200
    moved = client.post(
        f"/ops/api/qc/episode/{ep1}/reassign", headers=OFFICE, json={"to": "b@hungama.com"}
    )
    assert moved.status_code == 200
    assert sign_in("qc@hungama.com") == 200
    refused = decide(ep1, "SIGN_OFF")
    assert refused.status_code == 409
    assert client.get(f"/ops/api/qc/episode/{ep1}", headers=OFFICE).json()["status"] == "REVIEW"


def test_a_claim_lapses_after_30_minutes_without_activity() -> None:
    order_id = rendered_order(authenticated_headers())
    ep1 = claim_next()
    with SessionLocal() as session:
        episode = session.get(QcEpisode, ep1)
        assert episode is not None
        episode.last_activity_at = datetime.now(UTC) - timedelta(minutes=31)
        session.commit()
    assert decide(ep1, "SIGN_OFF").status_code == 409
    assert client.get(f"/ops/api/qc/episode/{ep1}", headers=OFFICE).json()["claimed_by"] is None
    assert claim_next() == ep1  # claim eligible again, and the lapse is on record
    audit = client.get(f"/ops/api/video/{order_id}", headers=OFFICE).json()["audit"]
    assert any(a["payload"].get("reason") == "30 minutes with no activity" for a in audit)


def test_two_reviewers_never_get_the_same_episode() -> None:
    order_id = rendered_order(authenticated_headers())
    ids = [e["id"] for e in episodes_of(order_id)]
    taken = [claim_next() for _ in range(3)]
    assert taken == ids
    assert client.post("/ops/api/qc/next", headers=OFFICE, json={}).json()["id"] is None


@pytest.mark.parametrize(
    ("hours_ago", "expected"),
    [(8, "none"), (9, "amber"), (10, "amber"), (10 + 1 / 60, "red"), (12, "breached")],
)
def test_time_left_bands(hours_ago: float, expected: str) -> None:
    now = datetime.now(UTC)
    assert band(now - timedelta(hours=hours_ago), now) == expected


def test_leads_see_red_and_breached_alerts() -> None:
    order_id = rendered_order(authenticated_headers())
    ep1, ep2, _ = (e["id"] for e in episodes_of(order_id))
    set_request_time(ep1, 10.5)
    set_request_time(ep2, 12.5)
    assert client.get("/ops/api/qc/alerts", headers=OFFICE).json() == []  # reviewer: none
    member("lead@hungama.com", "lead")
    assert sign_in("lead@hungama.com") == 200
    alerts = client.get("/ops/api/qc/alerts", headers=OFFICE).json()
    assert [(a["id"], a["band"]) for a in alerts] == [(ep2, "breached"), (ep1, "red")]


def test_test_entries_are_hidden_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("starme.api.is_test_account", lambda ref: True)
    order_id = rendered_order(authenticated_headers("qa"))
    assert client.get("/ops/api/qc", headers=OFFICE).json()["review"] == []
    assert client.get("/ops/api/entries", headers=OFFICE).json()["total"] == 0
    assert client.get("/ops/api/overview", headers=OFFICE).json()["videos"] == 0
    shown = client.get("/ops/api/qc?test=true", headers=OFFICE).json()["review"]
    assert {r["order_id"] for r in shown} == {order_id} and shown[0]["is_test"] is True
    assert client.post("/ops/api/qc/next", headers=OFFICE, json={}).json()["id"] is None
    assert client.post("/ops/api/qc/next", headers=OFFICE, json={"test": True}).json()["id"]


def test_audit_trail_names_the_reviewer_and_exports_as_csv() -> None:
    order_id = rendered_order(authenticated_headers())
    episode = claim_next()
    decide(episode, "SIGN_OFF", note="clean")
    audit = client.get(f"/ops/api/video/{order_id}", headers=OFFICE).json()["audit"]
    signed = next(a for a in audit if a["type"] == "qc.signed_off")
    assert signed["by"] == "qc@hungama.com" and signed["actor_type"] == "ops"
    assert signed["payload"]["note"] == "clean"
    assert set(signed["payload"]["checklist"].values()) == {"pass"}
    csv = client.get(f"/ops/api/video/{order_id}/audit.csv", headers=OFFICE).text.splitlines()
    kinds = [line.split(",")[1] for line in csv[1:]]
    assert (
        kinds.index("qc.entered_review") < kinds.index("qc.claimed") < kinds.index("qc.signed_off")
    )


def test_waiting_for_user_is_not_counted_as_rendering() -> None:
    from tests.test_workflow import create_consent, create_order

    headers = authenticated_headers("fl")
    create_order(headers, create_consent(headers))  # inline: lands at first look
    now = client.get("/ops/api/overview", headers=OFFICE).json()["now_by_status"]
    assert now == {"AWAITING_FIRST_LOOK": 1}


def test_no_ai_label_no_sign_off_and_the_score_gate_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Product 24/11/2026 answer 1: the label always locks; scores and
    provenance lock only once release mode (qa_score_gate) is on."""
    from starme.models import QcRendition

    rendered_order(authenticated_headers())
    episode = claim_next()
    page = client.get(f"/ops/api/qc/episode/{episode}", headers=OFFICE).json()
    assert page["lock"] is None
    assert page["warnings"] == ["Scores missing", "Provenance missing"]

    monkeypatch.setattr(get_settings(), "qa_score_gate", True)
    assert decide(episode, "SIGN_OFF").json()["detail"] == "Scores missing"
    monkeypatch.setattr(get_settings(), "qa_score_gate", False)

    with SessionLocal() as session:
        for rendition in session.query(QcRendition).filter_by(qc_episode_id=episode):
            rendition.ai_label = False
        session.commit()
    assert decide(episode, "SIGN_OFF").json()["detail"] == "AI label missing"


def test_final_encode_burns_the_label(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from starme import episode_assembly
    from starme.media_pipeline import MediaProbe

    commands: list[list[str]] = []
    monkeypatch.setattr(episode_assembly, "_run", commands.append)
    monkeypatch.setattr(
        episode_assembly, "probe_media", lambda _: MediaProbe(5, 1080, 1920, "h264", False)
    )
    part = tmp_path / "p.mp4"
    episode_assembly._concat_encode([part], tmp_path / "a.mp4", width=1080, height=1920)
    episode_assembly._concat_encode([part], tmp_path / "b.mp4", width=1080, height=1920, label=True)
    plain, labelled = commands
    assert str(episode_assembly.AI_LABEL) not in plain
    assert str(episode_assembly.AI_LABEL) in labelled and episode_assembly.AI_LABEL.is_file()
    assert "overlay=W-w-32:64" in " ".join(labelled)


def test_support_rerender_needs_admin_a_ticket_and_queues_one_render(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Product 24/11/2026 answer 11: Engineering starts a support re-render
    with the ticket ID; the 12 hour clock starts at the ticket's acceptance."""
    queued: list[str] = []
    monkeypatch.setattr("starme.qc.enqueue_full_render", queued.append)
    rendered_order(authenticated_headers())
    episode = claim_next()
    assert decide(episode, "SIGN_OFF").status_code == 200
    url = f"/ops/api/qc/episode/{episode}/support-rerender"
    accepted = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    body = {"ticket_id": "SUP-123", "accepted_at": accepted}

    assert client.post(url, headers=OFFICE, json=body).status_code == 403  # reviewer
    member("eng@hungama.com", "admin")
    assert sign_in("eng@hungama.com") == 200
    future = {**body, "accepted_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()}
    assert client.post(url, headers=OFFICE, json=future).status_code == 422

    started = client.post(url, headers=OFFICE, json=body)
    assert started.status_code == 200
    page = started.json()
    assert page["status"] == "RENDERING" and page["render_type"] == "Support re-render"
    assert datetime.fromisoformat(page["request_time"]) == datetime.fromisoformat(accepted)
    assert len(queued) == 1
    assert client.post(url, headers=OFFICE, json=body).status_code == 409  # no second render
    assert len(queued) == 1


def test_cancel_shows_the_user_a_needs_you_card_and_episode_chips() -> None:
    """Product 24/11/2026 answers 5 and 7: per-episode chips, and Backend
    applies the cancel table (first render: the slot goes back)."""
    headers = authenticated_headers()
    order_id = rendered_order(headers)
    ep1, ep2, _ = (e["id"] for e in episodes_of(order_id))
    assert claim_next() == ep1 and decide(ep1, "SIGN_OFF").status_code == 200
    assert claim_next() == ep2
    cancelled = decide(
        ep2, "CANCEL", ONE_FAIL, cancel_reason="Render provider outage", note="provider down"
    )
    assert cancelled.status_code == 200

    order = client.get(f"/v1/orders/{order_id}", headers=headers).json()
    chips = {c["episode_number"]: c for c in order["episode_status"]}
    assert [chips[n]["status"] for n in (1, 2, 3)] == ["READY", "CANCELLED", "MAKING"]
    card = chips[2]["needs_you"]
    assert card["returned"] == "SLOT" and card["action"] == "TRY_AGAIN"
    assert "video service was down" in card["body"] and "slot is back" in card["body"]
    assert chips[1]["needs_you"] is None
    assert [e["episode_number"] for e in order["episodes"]] == [1]

    audit = client.get(f"/ops/api/video/{order_id}", headers=OFFICE).json()["audit"]
    outcome = next(a for a in audit if a["type"] == "qc.cancelled")["payload"]["user_outcome"]
    assert outcome["returned"] == "SLOT" and outcome["card"] == "written"
