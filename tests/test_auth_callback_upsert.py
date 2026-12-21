"""auth/routes.py::callback user upsert: admin assignment + profile refresh.

The OIDC exchange itself is covered end-to-end (respx + signed JWT) in
test_auth_routes.py; here the client dependency is swapped for a stub that
returns fixed claims so each case states only the claims that matter.
"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from trip_tracker.app import create_app
from trip_tracker.auth.oidc import OIDCClaims
from trip_tracker.auth.routes import _client_dep
from trip_tracker.models.user import User

ADMIN_GROUP = "trip-tracker:admin"  # Settings.admin_group default


class _StubOIDCClient:
    def __init__(self, claims: OIDCClaims) -> None:
        self._claims = claims

    async def exchange_code(self, *, code: str, verifier: str, http: object) -> OIDCClaims:
        return self._claims


async def _login(db_url: str, monkeypatch: pytest.MonkeyPatch, claims: OIDCClaims) -> None:
    monkeypatch.setenv("DATABASE_URL", db_url)
    app = create_app()
    app.dependency_overrides[_client_dep] = lambda: _StubOIDCClient(claims)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            cookies={"tt_oauth_state": "st", "tt_oauth_pkce": "v" * 64},
        ) as client,
    ):
        r = await client.get(
            "/auth/callback", params={"code": "c", "state": "st"}, follow_redirects=False
        )
    assert r.status_code == 302
    assert "tt_session" in r.cookies


async def _get(db: AsyncSession, sub: str) -> User:
    db.expire_all()
    return (await db.execute(select(User).where(User.oidc_subject == sub))).scalar_one()


async def _seed_existing(db: AsyncSession) -> None:
    db.add(User(oidc_subject="first", email="first@x.com", display_name="first"))
    await db.commit()


@pytest.mark.asyncio
async def test_first_user_becomes_admin_without_group(db_url, monkeypatch, db_session) -> None:
    await _login(db_url, monkeypatch, OIDCClaims(sub="s1", email="a@x.com", groups=[]))

    assert (await db_session.execute(select(func.count()).select_from(User))).scalar_one() == 1
    assert (await _get(db_session, "s1")).is_admin is True


@pytest.mark.asyncio
async def test_later_user_in_admin_group_becomes_admin(db_url, monkeypatch, db_session) -> None:
    await _seed_existing(db_session)

    await _login(
        db_url, monkeypatch, OIDCClaims(sub="s2", email="b@x.com", groups=["x", ADMIN_GROUP])
    )

    assert (await _get(db_session, "s2")).is_admin is True


@pytest.mark.asyncio
async def test_later_user_outside_admin_group_is_not_admin(db_url, monkeypatch, db_session) -> None:
    await _seed_existing(db_session)

    await _login(db_url, monkeypatch, OIDCClaims(sub="s3", email="c@x.com", groups=["users"]))

    user = await _get(db_session, "s3")
    assert user.is_admin is False
    # No preferred_username claim: display name falls back to the email.
    assert user.display_name == "c@x.com"


@pytest.mark.asyncio
async def test_existing_user_email_and_name_are_updated(db_url, monkeypatch, db_session) -> None:
    db_session.add(User(oidc_subject="s4", email="old@x.com", display_name="Old Name"))
    await db_session.commit()

    await _login(
        db_url,
        monkeypatch,
        OIDCClaims(sub="s4", email="new@x.com", preferred_username="newname", groups=[]),
    )

    user = await _get(db_session, "s4")
    assert user.email == "new@x.com"
    assert user.display_name == "newname"
    assert (await db_session.execute(select(func.count()).select_from(User))).scalar_one() == 1


@pytest.mark.asyncio
async def test_existing_user_keeps_name_when_claim_has_no_username(
    db_url, monkeypatch, db_session
) -> None:
    db_session.add(User(oidc_subject="s5", email="old@x.com", display_name="Kept"))
    await db_session.commit()

    await _login(db_url, monkeypatch, OIDCClaims(sub="s5", email="new@x.com", groups=[]))

    user = await _get(db_session, "s5")
    assert user.email == "new@x.com"
    assert user.display_name == "Kept"


@pytest.mark.asyncio
async def test_existing_user_promoted_when_added_to_admin_group(
    db_url, monkeypatch, db_session
) -> None:
    await _seed_existing(db_session)
    db_session.add(User(oidc_subject="s6", email="d@x.com", display_name="d", is_admin=False))
    await db_session.commit()

    await _login(db_url, monkeypatch, OIDCClaims(sub="s6", email="d@x.com", groups=[ADMIN_GROUP]))

    assert (await _get(db_session, "s6")).is_admin is True


@pytest.mark.asyncio
async def test_existing_admin_not_demoted_when_group_absent(
    db_url, monkeypatch, db_session
) -> None:
    """Current behaviour: the group only ever grants admin; it never revokes it."""
    db_session.add(User(oidc_subject="s7", email="e@x.com", display_name="e", is_admin=True))
    await db_session.commit()

    await _login(db_url, monkeypatch, OIDCClaims(sub="s7", email="e@x.com", groups=[]))

    assert (await _get(db_session, "s7")).is_admin is True
