# Copyright 2025 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

import contextlib
import uuid
from collections.abc import AsyncGenerator

import httpx
import pytest
import pytest_asyncio
import redis.asyncio as aioredis
from fastapi_users.authentication.strategy.redis import RedisStrategy
from fastapi_users.db import SQLAlchemyUserDatabase
from sqladmin.models import ModelViewMeta
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.decl_api import DeclarativeMeta

from harbinger import models, schemas
from harbinger.config import admin
from harbinger.config.app import app
from harbinger.config.dependencies import get_db
from harbinger.database.database import get_async_session
from harbinger.database.users import UserManager, get_redis_strategy
from harbinger.worker.client import get_client


def test_admin_models():
    """
    Tests that all SQLAdmin ModelViews are correctly configured and map to a real SQLAlchemy model.
    """
    database_objects = {name: cls for name, cls in models.__dict__.items() if isinstance(cls, DeclarativeMeta)}

    admin_models = {
        name: cls for name, cls in admin.__dict__.items() if isinstance(cls, ModelViewMeta) and name != "ModelView"
    }

    assert admin_models, "No SQLAdmin ModelViews were found to test."

    for name, value in admin_models.items():
        assert value.name != "", f"The `name` attribute of the ModelView '{name}' is unset."
        assert value.name in database_objects, (
            f"The ModelView '{name}' points to a database object '{value.name}' that does not exist."
        )


@pytest_asyncio.fixture(scope="function")
async def admin_test_env(
    db_session: AsyncSession,
    redis_dsn: str,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[tuple[httpx.AsyncClient, UserManager, RedisStrategy[models.User, uuid.UUID]], None]:
    """Configures HTTP client, DB session, and Redis strategy for /admin and /auth routes."""
    redis_client = await aioredis.from_url(redis_dsn, decode_responses=True)
    strategy: RedisStrategy[models.User, uuid.UUID] = RedisStrategy(redis_client, lifetime_seconds=3600)

    @contextlib.asynccontextmanager
    async def override_session_context():
        yield db_session

    monkeypatch.setattr(admin, "get_async_session_context", override_session_context)
    monkeypatch.setattr(admin, "get_redis_strategy", lambda: strategy)

    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[get_async_session] = lambda: db_session
    app.dependency_overrides[get_redis_strategy] = lambda: strategy
    app.dependency_overrides[get_client] = lambda: None

    user_db: SQLAlchemyUserDatabase[models.User, uuid.UUID] = SQLAlchemyUserDatabase(db_session, models.User)
    user_manager = UserManager(user_db)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://test") as http_client:
        yield http_client, user_manager, strategy

    app.dependency_overrides.pop(get_db, None)
    app.dependency_overrides.pop(get_async_session, None)
    app.dependency_overrides.pop(get_redis_strategy, None)
    app.dependency_overrides.pop(get_client, None)
    await redis_client.aclose()


@pytest.mark.asyncio
async def test_admin_login_rejects_wrong_and_edge_case_passwords(
    admin_test_env: tuple[httpx.AsyncClient, UserManager, RedisStrategy],
):
    client, user_manager, _ = admin_test_env
    correct_password = "CorrectHorse!Battery9Staple"
    user = await user_manager.create(
        schemas.UserCreate(
            email="operator@victim.example",
            password=correct_password,
            is_active=True,
            is_superuser=True,
            is_verified=True,
        ),
    )

    control_resp = await client.post(
        "/auth/login",
        data={"username": "operator@victim.example", "password": "totally-wrong-password-xyz"},
    )
    assert control_resp.status_code == 400

    for bad_password in [
        "totally-wrong-password-xyz",
        "",
        "   ",
        "\x00",
        user.hashed_password,
    ]:
        client.cookies.clear()
        resp = await client.post(
            "/admin/login",
            data={"username": "operator@victim.example", "password": bad_password},
        )
        assert resp.status_code == 400, f"Expected 400 for password={bad_password!r}, got {resp.status_code}"

        admin_resp = await client.get("/admin/")
        assert admin_resp.status_code == 302
        assert "/admin/login" in admin_resp.headers["location"]


@pytest.mark.asyncio
async def test_admin_login_rejects_unknown_user_and_missing_fields(
    admin_test_env: tuple[httpx.AsyncClient, UserManager, RedisStrategy],
):
    client, _, _ = admin_test_env

    unknown_resp = await client.post(
        "/admin/login",
        data={"username": "nobody@victim.example", "password": "any-password"},
    )
    assert unknown_resp.status_code == 400

    nul_username_resp = await client.post(
        "/admin/login",
        data={"username": "nobody\x00@victim.example", "password": "any-password"},
    )
    assert nul_username_resp.status_code == 400

    missing_fields_resp = await client.post("/admin/login", data={})
    assert missing_fields_resp.status_code == 400


@pytest.mark.asyncio
async def test_admin_requires_active_superuser_on_login_and_cookie_auth(
    admin_test_env: tuple[httpx.AsyncClient, UserManager, RedisStrategy],
):
    client, user_manager, strategy = admin_test_env
    password = "ValidOperatorPassword!123"
    regular_email = "regular@victim.example"
    inactive_email = "inactive-admin@victim.example"

    await user_manager.create(
        schemas.UserCreate(
            email=regular_email,
            password=password,
            is_active=True,
            is_superuser=False,
            is_verified=True,
        ),
    )
    inactive_superuser = await user_manager.create(
        schemas.UserCreate(
            email=inactive_email,
            password=password,
            is_active=False,
            is_superuser=True,
            is_verified=True,
        ),
    )
    stale_token = await strategy.write_token(inactive_superuser)

    # Regular non-superuser cannot log in to /admin/login even with valid password
    reg_login = await client.post(
        "/admin/login",
        data={"username": regular_email, "password": password},
    )
    assert reg_login.status_code == 400

    # Regular non-superuser with a valid /auth/login cookie still cannot access /admin/
    client.cookies.clear()
    auth_login = await client.post(
        "/auth/login",
        data={"username": regular_email, "password": password},
    )
    assert auth_login.status_code == 204
    assert client.cookies.get("fastapiusersauth")
    reg_admin_get = await client.get("/admin/")
    assert reg_admin_get.status_code == 302
    assert "/admin/login" in reg_admin_get.headers["location"]

    # Inactive superuser cannot log in to /admin/login or access /admin/ with a pre-existing token
    client.cookies.clear()
    inactive_login = await client.post(
        "/admin/login",
        data={"username": inactive_email, "password": password},
    )
    assert inactive_login.status_code == 400

    client.cookies.set("fastapiusersauth", stale_token)
    inactive_admin_get = await client.get("/admin/")
    assert inactive_admin_get.status_code == 302
    assert "/admin/login" in inactive_admin_get.headers["location"]


@pytest.mark.asyncio
async def test_admin_allows_valid_active_superuser_and_logs_out(
    admin_test_env: tuple[httpx.AsyncClient, UserManager, RedisStrategy],
):
    client, user_manager, strategy = admin_test_env
    password = "CorrectHorse!Battery9Staple"
    admin_email = "admin@victim.example"
    await user_manager.create(
        schemas.UserCreate(
            email=admin_email,
            password=password,
            is_active=True,
            is_superuser=True,
            is_verified=True,
        ),
    )

    keys_baseline = set(await strategy.redis.keys(f"{strategy.key_prefix}*"))

    login_resp = await client.post(
        "/admin/login",
        data={"username": admin_email, "password": password},
    )
    assert login_resp.status_code == 302
    assert login_resp.headers["location"].endswith("/admin/")
    captured_session_cookie = client.cookies.get("session")
    assert captured_session_cookie

    keys_after_login = set(await strategy.redis.keys(f"{strategy.key_prefix}*"))
    new_keys = keys_after_login - keys_baseline
    assert len(new_keys) == 1

    index_resp = await client.get("/admin/")
    assert index_resp.status_code == 200

    logout_resp = await client.get("/admin/logout")
    assert logout_resp.status_code == 302

    keys_after_logout = set(await strategy.redis.keys(f"{strategy.key_prefix}*"))
    assert keys_after_logout == keys_baseline

    # Even replaying the captured pre-logout session cookie must fail after server-side token revocation
    client.cookies.set("session", captured_session_cookie)
    after_logout = await client.get("/admin/")
    assert after_logout.status_code == 302
    assert "/admin/login" in after_logout.headers["location"]


@pytest.mark.asyncio
async def test_admin_cookie_auth_superuser_and_logout_revocation(
    admin_test_env: tuple[httpx.AsyncClient, UserManager, RedisStrategy],
):
    """Verifies harbinger_create_user defaults (is_verified=False) and /auth/login cookie logout."""
    client, user_manager, strategy = admin_test_env
    password = "CorrectHorse!Battery9Staple"
    admin_email = "cli-admin@victim.example"
    await user_manager.create(
        schemas.UserCreate(
            email=admin_email,
            password=password,
            is_active=True,
            is_superuser=True,
            is_verified=False,
        ),
    )

    keys_baseline = set(await strategy.redis.keys(f"{strategy.key_prefix}*"))

    auth_login = await client.post(
        "/auth/login",
        data={"username": admin_email, "password": password},
    )
    assert auth_login.status_code == 204
    captured_cookie = client.cookies.get("fastapiusersauth")
    assert captured_cookie

    index_resp = await client.get("/admin/")
    assert index_resp.status_code == 200

    logout_resp = await client.get("/admin/logout")
    assert logout_resp.status_code == 302
    assert "/admin/login" in logout_resp.headers["location"]

    keys_after_logout = set(await strategy.redis.keys(f"{strategy.key_prefix}*"))
    assert keys_after_logout == keys_baseline

    # Replaying the captured /auth/login cookie must also fail after /admin/logout
    client.cookies.set("fastapiusersauth", captured_cookie)
    after_logout = await client.get("/admin/")
    assert after_logout.status_code == 302
    assert "/admin/login" in after_logout.headers["location"]
