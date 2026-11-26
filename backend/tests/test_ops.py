import pytest
from fastapi.testclient import TestClient

from starme.config import get_settings
from starme.database import SessionLocal
from starme.main import app
from starme.models import OpsUser
from starme.ops_auth import hash_password
from tests.test_workflow import authenticated_headers, create_consent, create_order

client = TestClient(app)
OFFICE = {"X-Real-IP": "10.0.0.1"}
PASSWORD = "correct horse battery"


def member(email: str, role: str) -> None:
    with SessionLocal() as session:
        session.add(
            OpsUser(email=email, name=email, role=role, password_hash=hash_password(PASSWORD))
        )
        session.commit()


def sign_in(email: str, password: str = PASSWORD) -> int:
    client.cookies.clear()
    return client.post(
        "/ops/api/login", headers=OFFICE, json={"email": email, "password": password}
    ).status_code


@pytest.fixture(autouse=True)
def reviewer() -> None:
    member("qc@hungama.com", "reviewer")
    assert sign_in("qc@hungama.com") == 200


@pytest.fixture
def qc_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "video_qc_gate", True)


def rendered_order(headers: dict[str, str]) -> str:
    order = create_order(headers, create_consent(headers)).json()
    approved = client.post(
        f"/v1/orders/{order['id']}/first-look", headers=headers, json={"decision": "APPROVE"}
    )
    assert approved.status_code == 200
    return order["id"]


def test_ops_is_invisible_outside_the_office_network() -> None:
    assert client.get("/ops").status_code == 404
    assert client.get("/ops/api/overview", headers={"X-Real-IP": "203.0.113.9"}).status_code == 404
    assert client.get("/ops/api/overview", headers={"X-Real-IP": "not-an-ip"}).status_code == 404
    assert client.get("/ops", headers=OFFICE).status_code == 200
    for path in ["overview?days=7", "entries", "pipeline"]:
        assert client.get(f"/ops/api/{path}", headers=OFFICE).status_code == 200


def test_data_needs_a_signed_in_member() -> None:
    client.post("/ops/api/logout", headers=OFFICE)
    assert client.get("/ops", headers=OFFICE).status_code == 200  # the sign-in page itself
    assert client.get("/ops/api/entries", headers=OFFICE).status_code == 401
    assert client.get("/ops/api/me", headers=OFFICE).status_code == 401
    assert sign_in("qc@hungama.com", "wrong password") == 401
    assert sign_in("nobody@hungama.com") == 401
    assert sign_in("qc@hungama.com") == 200
    assert client.get("/ops/api/me", headers=OFFICE).json()["role"] == "reviewer"


def test_five_wrong_passwords_lock_the_account() -> None:
    for _ in range(5):
        assert sign_in("qc@hungama.com", "wrong password") == 401
    assert sign_in("qc@hungama.com") == 429


@pytest.mark.usefixtures("qc_gate")
def test_viewer_can_look_but_not_decide() -> None:
    order_id = rendered_order(authenticated_headers())
    member("view@hungama.com", "viewer")
    assert sign_in("view@hungama.com") == 200
    assert client.get(f"/ops/api/video/{order_id}", headers=OFFICE).status_code == 200
    assert client.post("/ops/api/qc/next", headers=OFFICE, json={}).status_code == 403
    assert client.get("/ops/api/team", headers=OFFICE).status_code == 403


def test_admin_adds_a_member_who_signs_in_with_the_temporary_password() -> None:
    member("admin@hungama.com", "admin")
    assert sign_in("admin@hungama.com") == 200
    added = client.post(
        "/ops/api/team",
        headers=OFFICE,
        json={"email": "New@Hungama.com", "name": "New", "role": "viewer"},
    ).json()
    assert added["email"] == "new@hungama.com"
    assert sign_in("new@hungama.com", added["temporary_password"]) == 200
    changed = client.post(
        "/ops/api/password",
        headers=OFFICE,
        json={"current": added["temporary_password"], "new": "a much better password"},
    )
    assert changed.status_code == 200
    assert sign_in("new@hungama.com", "a much better password") == 200


def test_team_password_lets_any_email_in_as_a_reviewer(monkeypatch: pytest.MonkeyPatch) -> None:
    from pydantic import SecretStr

    monkeypatch.setattr(get_settings(), "ops_shared_password", SecretStr("Team@Pass1"))
    assert sign_in("anyone@hungama.com", "Team@Pass1") == 200
    assert client.get("/ops/api/me", headers=OFFICE).json()["role"] == "reviewer"
    assert sign_in("qc@hungama.com", "Team@Pass1") == 200  # existing member too
    assert sign_in("qc@hungama.com") == 200  # personal password still works
    assert sign_in("not-an-email", "Team@Pass1") == 401
    assert sign_in("anyone@hungama.com", "team@pass1") == 401


def test_video_page_shows_the_character_sheet(tmp_path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    from starme.catalogue import SYNTHETIC_SHELLS
    from starme.higgsfield import sheet_folder
    from starme.models import Order

    settings = get_settings()
    monkeypatch.setattr(settings, "faces_dir", str(tmp_path))
    monkeypatch.setattr(settings, "render_work_dir", str(tmp_path / "renders"))
    headers = authenticated_headers("sheet-1")
    order_id = create_order(headers, create_consent(headers)).json()["id"]
    with SessionLocal() as session:
        tester = session.get(Order, order_id).tester_reference  # type: ignore[union-attr]
    (tmp_path / f"{tester}.png").write_bytes(b"portrait")
    page = f"/ops/api/video/{order_id}"
    assert client.get(page, headers=OFFICE).json()["render_images"] == ["portrait"]

    costume = next(s for s in SYNTHETIC_SHELLS if s.id == "ek-love-story-001").role_video_desc
    folder = sheet_folder(b"portrait", costume, settings)
    folder.mkdir(parents=True)
    (folder / "sheet.png").write_bytes(b"SHEET")
    assert client.get(page, headers=OFFICE).json()["render_images"] == ["portrait", "sheet"]
    got = client.get(f"{page}/image/sheet", headers=OFFICE)
    assert got.status_code == 200 and got.content == b"SHEET"
    assert client.get(f"{page}/image/closeup", headers=OFFICE).status_code == 404
    client.cookies.clear()
    assert client.get(f"{page}/image/sheet", headers=OFFICE).status_code == 401


def test_artwork_spot_check_filter_and_takedown_regenerates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Product 24/11/2026 answer 1: daily spot check of released artwork;
    Take down hides it at once and generates a new one on the same job."""
    from starme.models import ArtworkSwap

    queued: list[str] = []
    monkeypatch.setattr("starme.jobs.enqueue_artwork_swap", queued.append)
    with SessionLocal() as session:
        row = ArtworkSwap(
            tester_reference="spot-user",
            source_image_url="https://cdn.example/selfie.png",
            shell_id="camouflage-001",
            artwork_url="https://cdn.example/art.png",
            status="succeeded",
            result_url="https://cdn.example/out.png",
        )
        session.add(row)
        session.commit()
        swap_id = row.id

    def spot(value: str) -> list[str]:
        rows = client.get(f"/ops/api/entries?spot={value}", headers=OFFICE).json()["rows"]
        return [r["id"] for r in rows]

    assert swap_id in spot("unchecked") and swap_id not in spot("checked")
    checked = client.post(f"/ops/api/artwork/{swap_id}/spot-check", headers=OFFICE, json={})
    assert checked.status_code == 200
    assert checked.json()["spot_checked_by"] == "qc@hungama.com"
    assert swap_id in spot("checked") and swap_id not in spot("unchecked")

    down = client.post(f"/ops/api/artwork/{swap_id}/takedown", headers=OFFICE, json={"note": "x"})
    assert down.status_code == 200
    body = down.json()
    assert body["status"] == "queued" and body["result"] is None
    assert queued == [swap_id]
    again = client.post(f"/ops/api/artwork/{swap_id}/takedown", headers=OFFICE, json={})
    assert again.status_code == 409 and queued == [swap_id]
