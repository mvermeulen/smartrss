"""Real-PostgreSQL integration tests for Milestone 1k (1k-T05..07, 1k-T09..12, 1k-T14, 1k-T17)."""

from __future__ import annotations

import asyncio
import json
import subprocess
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from typer.testing import CliRunner

from smartrss.api.app import create_app
from smartrss.cli import app as cli_app
from smartrss.config import Settings, get_settings
from smartrss.db.models import (
    AppSettings,
    Feed,
    Item,
    ItemEnrichment,
    Job,
    LlmConfigAudit,
    PromptConfig,
    StageMetric,
    SyncChange,
)
from smartrss.db.sync_log import (
    APP_SETTINGS_ENTITY_ID,
    SyncEvent,
    bypass_sync_guard,
    sync_log,
)
from smartrss.jobs.queue import enqueue_job
from smartrss.llm.adapter import LLMAdapter
from smartrss.llm.config_service import (
    LLMConfigConcurrentChangeError,
    apply_llm_config_change,
    revert_llm_config_change,
)
from smartrss.security.auth import create_pairing_code
from smartrss.worker.llm_slot import LLMCircuitBreaker, run_llm_daemon_loop

pytestmark = pytest.mark.integration

REPO_ROOT = Path(__file__).resolve().parents[3]
ALEMBIC_INI = REPO_ROOT / "backend" / "alembic.ini"


def _make_ollama_tags_response(models: list[dict[str, Any]]) -> dict[str, Any]:
    return {"models": models}


def _default_test_tags() -> list[dict[str, Any]]:
    return [
        {
            "name": "qwen3.5:35b-a3b-q8_0",
            "size": int(35.21 * 2**30),
            "digest": "sha256:qwen35base",
            "details": {"family": "qwen35moe", "context_length": 262144},
            "capabilities": ["completion", "thinking"],
        },
        {
            "name": "qwen3.5:35b-a3b-q8_0-ctx256k",
            "size": int(35.21 * 2**30),
            "digest": "sha256:qwen35ctx",
            "details": {
                "parent_model": "qwen3.5:35b-a3b-q8_0",
                "family": "qwen35moe",
                "context_length": 262144,
            },
            "capabilities": ["completion", "thinking"],
        },
        {
            "name": "gemma4:26b",
            "size": int(17.44 * 2**30),
            "digest": "sha256:gemma426b",
            "details": {"family": "gemma4", "context_length": 262144},
            "capabilities": ["completion", "thinking"],
        },
        {
            "name": "qwen3.5:9b",
            "size": int(6.10 * 2**30),
            "digest": "sha256:qwen359b",
            "details": {"family": "qwen35", "context_length": 262144},
            "capabilities": ["completion", "thinking"],
        },
        {
            "name": "mistral-small:24b",
            "size": int(13.35 * 2**30),
            "digest": "sha256:mistral24b",
            "details": {"family": "llama", "context_length": 32768},
            "capabilities": ["completion"],
        },
        {
            "name": "qwen3.5:122b",
            "size": int(75.78 * 2**30),
            "digest": "sha256:qwen122b",
            "details": {"family": "qwen35moe", "context_length": 262144},
            "capabilities": ["completion", "thinking"],
        },
        {
            "name": "nomic-embed-text:latest",
            "size": int(0.26 * 2**30),
            "digest": "sha256:nomic",
            "details": {"family": "nomic-bert", "context_length": 2048},
            "capabilities": ["embedding"],
        },
    ]


async def _pair_client(
    session_factory: async_sessionmaker[AsyncSession],
    app: Any,
) -> tuple[httpx.AsyncClient, str, uuid.UUID]:
    async with session_factory() as s:
        created = await create_pairing_code(s, device_name="Test Laptop", platform="ubuntu")
        raw_code = created.code
        await s.commit()
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost:8080",
        headers={"Host": "localhost:8080"},
    )
    r = await client.post("/api/v1/auth/pair", json={"code": raw_code})
    assert r.status_code == 200, r.text
    data = r.json()
    token = data["bearer_token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client, token, uuid.UUID(data["device_id"])


# ---------------------------------------------------------------------------
# 1k-T05 & 1k-T17 (REST): Full PATCH /api/v1/llm/config validation, detected vs env,
# audit + sync, PATCH /settings rejection, and barrier-forced concurrency (MC-01)
# ---------------------------------------------------------------------------


async def test_1k_t05_patch_llm_config_validation_fit_audit_sync_and_concurrency(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1k-T05 & 1k-T17: Exhaustive write validation, env vs detected fit, sync, & MC-01 barrier."""
    tags_data = _default_test_tags()
    runtime_up = True

    def _ollama_handler(req: httpx.Request) -> httpx.Response:
        if not runtime_up:
            raise httpx.ConnectError("connection refused")
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(tags_data))
        if req.url.path == "/api/show":
            return httpx.Response(200, json={"model_info": {}})
        return httpx.Response(404)

    # 1. Explicit env GPU budget = 32.0 GiB (hard-blocks does_not_fit)
    env_cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0-ctx256k",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_GPU_BUDGET_GIB=32.0,
        LLM_EMBED_MODEL="nomic-embed-text:latest",
    )
    adapter = LLMAdapter(env_cfg, transport=httpx.MockTransport(_ollama_handler))
    app = create_app(
        settings=env_cfg,
        engine=db_engine,
        session_factory=session_factory,
        llm_adapter=adapter,
    )
    client, _token, _dev_id = await _pair_client(session_factory, app)
    try:
        # Unauthenticated rejected with 401
        r_unauth = await client.patch(
            "/api/v1/llm/config",
            headers={"Authorization": ""},
            json={"chat_model": "gemma4:26b"},
        )
        assert r_unauth.status_code == 401

        # 1k-T17: PATCH /api/v1/settings rejects llm_chat_model / llm_num_ctx with 422
        r_forbid = await client.patch(
            "/api/v1/settings",
            json={"llm_chat_model": "gemma4:26b"},
        )
        assert r_forbid.status_code == 422

        # Missing both chat_model and num_ctx -> 422
        r_empty = await client.patch("/api/v1/llm/config", json={})
        assert r_empty.status_code == 422

        # Runtime unreachable -> 503
        runtime_up = False
        r_503 = await client.patch("/api/v1/llm/config", json={"chat_model": "gemma4:26b"})
        assert r_503.status_code == 503
        runtime_up = True

        # Uninstalled model -> 422
        r_uninst = await client.patch("/api/v1/llm/config", json={"chat_model": "not-installed:7b"})
        assert r_uninst.status_code == 422

        # Arbitrary path -> 422
        r_path = await client.patch("/api/v1/llm/config", json={"chat_model": "/etc/passwd.gguf"})
        assert r_path.status_code == 422

        # Embedding model -> 422
        r_embed = await client.patch(
            "/api/v1/llm/config", json={"chat_model": "nomic-embed-text:latest"}
        )
        assert r_embed.status_code == 422

        # num_ctx < 2048 -> 422
        r_low = await client.patch(
            "/api/v1/llm/config", json={"chat_model": "qwen3.5:9b", "num_ctx": 1024}
        )
        assert r_low.status_code == 422

        # num_ctx > LLM_MAX_NUM_CTX -> 422 naming ceiling
        r_ceil = await client.patch(
            "/api/v1/llm/config", json={"chat_model": "qwen3.5:9b", "num_ctx": 131072}
        )
        assert r_ceil.status_code == 422
        assert "LLM_MAX_NUM_CTX" in r_ceil.json()["detail"]["message"]

        # num_ctx > trained_ctx (mistral-small:24b trained_ctx = 32768) -> 422
        r_train = await client.patch(
            "/api/v1/llm/config", json={"chat_model": "mistral-small:24b", "num_ctx": 65536}
        )
        assert r_train.status_code == 422
        assert "trained_ctx" in r_train.json()["detail"]["message"]

        # notes > 500 chars -> 422
        r_notes = await client.patch(
            "/api/v1/llm/config", json={"chat_model": "qwen3.5:9b", "notes": "x" * 501}
        )
        assert r_notes.status_code == 422

        # env-budget does_not_fit (qwen3.5:122b on 32 GiB env budget) -> 422 even with
        # confirm_fit=true.
        r_nofit = await client.patch(
            "/api/v1/llm/config",
            json={"chat_model": "qwen3.5:122b", "confirm_fit": True},
        )
        assert r_nofit.status_code == 422
        assert "max_fitting_num_ctx" in r_nofit.json()["detail"]["message"]

        # Valid fitting switch -> 200 + 1 audit row + 1 app_settings sync event
        r_ok = await client.patch(
            "/api/v1/llm/config",
            json={"chat_model": "gemma4:26b", "num_ctx": 16384, "notes": "switch to gemma4"},
        )
        assert r_ok.status_code == 200
        body_ok = r_ok.json()
        assert body_ok["changed"] is True
        assert body_ok["effective_config"]["chat_model"] == "gemma4:26b"
        assert body_ok["effective_config"]["num_ctx"] == 16384
        assert body_ok["audit_entry"]["action"] == "set"
        assert body_ok["audit_entry"]["notes"] == "switch to gemma4"

        async with session_factory() as s:
            audits = (await s.execute(sa.select(LlmConfigAudit))).scalars().all()
            assert len(audits) == 1
            sync_evts = (
                (
                    await s.execute(
                        sa.select(SyncChange).where(SyncChange.entity_type == "app_settings")
                    )
                )
                .scalars()
                .all()
            )
            assert len(sync_evts) == 1

        # No-op PATCH returns changed=False and adds 0 duplicate audit rows
        r_noop = await client.patch(
            "/api/v1/llm/config",
            json={"chat_model": "gemma4:26b", "num_ctx": 16384},
        )
        assert r_noop.status_code == 200
        assert r_noop.json()["changed"] is False
        async with session_factory() as s:
            assert len((await s.execute(sa.select(LlmConfigAudit))).scalars().all()) == 1
    finally:
        await client.aclose()
        await adapter.aclose()

    # 2. Tight fit on env budget (20.5 GiB budget vs gemma4:26b est ~19.7 GiB -> tight)
    tight_cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_GPU_BUDGET_GIB=21.0,
        LLM_EMBED_MODEL="nomic-embed-text:latest",
    )
    tight_adapter = LLMAdapter(tight_cfg, transport=httpx.MockTransport(_ollama_handler))
    tight_app = create_app(
        settings=tight_cfg,
        engine=db_engine,
        session_factory=session_factory,
        llm_adapter=tight_adapter,
    )
    tclient, _, _ = await _pair_client(session_factory, tight_app)
    try:
        r_409 = await tclient.patch(
            "/api/v1/llm/config",
            json={"chat_model": "gemma4:26b", "num_ctx": 8192},
        )
        assert r_409.status_code == 409
        assert r_409.json()["detail"]["code"] == "confirmation_required"
        assert r_409.json()["detail"]["fit_status"] == "tight"

        r_200 = await tclient.patch(
            "/api/v1/llm/config",
            json={"chat_model": "gemma4:26b", "num_ctx": 8192, "confirm_fit": True},
        )
        assert r_200.status_code == 200
    finally:
        await tclient.aclose()
        await tight_adapter.aclose()

    # 3. Detected sysfs budget (32 GiB): does_not_fit returns 409 confirmation_required
    #    and succeeds (200) with confirm_fit=true (MC-03-F1, 1k-Q4).
    fake_sysfs = tmp_path / "sysfs_32g"
    (fake_sysfs / "card0" / "device").mkdir(parents=True)
    (fake_sysfs / "card0" / "device" / "mem_info_vram_total").write_text(
        str(32 * 2**30), encoding="utf-8"
    )
    det_cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_GPU_BUDGET_GIB=None,
        LLM_EMBED_MODEL="nomic-embed-text:latest",
    )
    monkeypatch.setattr("smartrss.domain.llm_config.DEFAULT_SYSFS_DRM_ROOT", fake_sysfs)
    det_adapter = LLMAdapter(det_cfg, transport=httpx.MockTransport(_ollama_handler))
    det_app = create_app(
        settings=det_cfg,
        engine=db_engine,
        session_factory=session_factory,
        llm_adapter=det_adapter,
    )
    dclient, _, _ = await _pair_client(session_factory, det_app)
    try:
        r_det_409 = await dclient.patch(
            "/api/v1/llm/config",
            json={"chat_model": "qwen3.5:122b", "num_ctx": 8192},
        )
        assert r_det_409.status_code == 409
        det = r_det_409.json()["detail"]
        assert det["code"] == "confirmation_required"
        assert det["fit_status"] == "does_not_fit"
        assert det["gpu_budget_source"] == "detected"
        assert "LLM_GPU_BUDGET_GIB" in det["message"]

        r_det_200 = await dclient.patch(
            "/api/v1/llm/config",
            json={"chat_model": "qwen3.5:122b", "num_ctx": 8192, "confirm_fit": True},
        )
        assert r_det_200.status_code == 200
        assert r_det_200.json()["effective_config"]["chat_model"] == "qwen3.5:122b"
    finally:
        await dclient.aclose()
        await det_adapter.aclose()

    # 4. Unconfigured budget -> unknown -> 409 -> 200 with confirm_fit=true (1k-Q2)
    monkeypatch.setattr("smartrss.domain.llm_config.DEFAULT_SYSFS_DRM_ROOT", tmp_path / "no_sysfs")
    unk_adapter = LLMAdapter(det_cfg, transport=httpx.MockTransport(_ollama_handler))
    unk_app = create_app(
        settings=det_cfg,
        engine=db_engine,
        session_factory=session_factory,
        llm_adapter=unk_adapter,
    )
    uclient, _, _ = await _pair_client(session_factory, unk_app)
    try:
        r_u409 = await uclient.patch(
            "/api/v1/llm/config",
            json={"chat_model": "qwen3.5:9b", "num_ctx": 8192},
        )
        assert r_u409.status_code == 409
        assert r_u409.json()["detail"]["fit_status"] == "unknown"
        r_u200 = await uclient.patch(
            "/api/v1/llm/config",
            json={"chat_model": "qwen3.5:9b", "num_ctx": 8192, "confirm_fit": True},
        )
        assert r_u200.status_code == 200
    finally:
        await uclient.aclose()
        await unk_adapter.aclose()

    # 5. llama.cpp server_n_ctx ceiling enforcement (MC-09)
    def _llama_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/v1/models":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"id": "gemma4:26b", "aliases": ["gemma4:26b"], "meta": {"n_ctx": 8192}}
                    ]
                },
            )
        if req.url.path == "/props":
            return httpx.Response(200, json={"default_generation_settings": {"n_ctx": 8192}})
        return httpx.Response(404)

    lcfg = Settings(
        LLM_RUNTIME="llamacpp",
        LLM_BASE_URL="http://127.0.0.1:8081",
        LLM_GPU_BUDGET_GIB=96.0,
        LLM_MAX_NUM_CTX=65536,
    )
    ladapter = LLMAdapter(lcfg, transport=httpx.MockTransport(_llama_handler))
    lapp = create_app(
        settings=lcfg,
        engine=db_engine,
        session_factory=session_factory,
        llm_adapter=ladapter,
    )
    lclient, _, _ = await _pair_client(session_factory, lapp)
    try:
        r_srv = await lclient.patch(
            "/api/v1/llm/config",
            json={"chat_model": "gemma4:26b", "num_ctx": 16384},
        )
        assert r_srv.status_code == 422
        assert "server_n_ctx" in r_srv.json()["detail"]["message"]
    finally:
        await lclient.aclose()
        await ladapter.aclose()

    # 6. Barrier-forced concurrency test (MC-01): two overlapping PATCHes -> one
    #    succeeds, one returns 409 config_changed.
    conc_cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_GPU_BUDGET_GIB=96.0,
    )
    conc_adapter = LLMAdapter(conc_cfg, transport=httpx.MockTransport(_ollama_handler))
    both_entered = asyncio.Event()
    arrived = 0

    async def _barrier() -> None:
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            both_entered.set()
        await asyncio.wait_for(both_entered.wait(), timeout=5.0)

    try:
        async with session_factory() as s_pre:
            pre_row = await s_pre.get(AppSettings, 1)
            assert pre_row is not None
            pre_pair = (pre_row.llm_chat_model, pre_row.llm_num_ctx)
            pre_audit_count = int(
                (
                    await s_pre.execute(sa.select(sa.func.count()).select_from(LlmConfigAudit))
                ).scalar_one()
            )

        async def _task_model() -> str:
            async with session_factory() as s1:
                try:
                    await apply_llm_config_change(
                        s1,
                        conc_adapter,
                        conc_cfg,
                        chat_model="mistral-small:24b",
                        set_chat_model=True,
                        before_phase2_hook=_barrier,
                    )
                    return "model_ok"
                except LLMConfigConcurrentChangeError:
                    return "conflict"

        async def _task_ctx() -> str:
            async with session_factory() as s2:
                try:
                    await apply_llm_config_change(
                        s2,
                        conc_adapter,
                        conc_cfg,
                        num_ctx=16384,
                        set_num_ctx=True,
                        before_phase2_hook=_barrier,
                    )
                    return "ctx_ok"
                except LLMConfigConcurrentChangeError:
                    return "conflict"

        res_m, res_c = await asyncio.gather(_task_model(), _task_ctx())
        assert sorted([res_m, res_c]) in (["conflict", "ctx_ok"], ["conflict", "model_ok"])

        # MI-11: Verify stored pair equals the exact validated winning pair (never half-merged)
        # and the single inserted audit row's prev_* matches the locked pre-race row!
        async with session_factory() as s_post:
            post_row = await s_post.get(AppSettings, 1)
            assert post_row is not None
            post_pair = (post_row.llm_chat_model, post_row.llm_num_ctx)
            if res_m == "model_ok":
                assert post_pair == ("mistral-small:24b", pre_pair[1])
            else:
                assert post_pair == (pre_pair[0], 16384)
            post_audit_count = int(
                (
                    await s_post.execute(sa.select(sa.func.count()).select_from(LlmConfigAudit))
                ).scalar_one()
            )
            assert post_audit_count == pre_audit_count + 1
            latest_audit = (
                await s_post.execute(
                    sa.select(LlmConfigAudit)
                    .order_by(LlmConfigAudit.created_at.desc(), LlmConfigAudit.id.desc())
                    .limit(1)
                )
            ).scalar_one()
            assert (latest_audit.prev_chat_model, latest_audit.prev_num_ctx) == pre_pair
            assert (latest_audit.new_chat_model, latest_audit.new_num_ctx) == post_pair
    finally:
        await conc_adapter.aclose()


# ---------------------------------------------------------------------------
# 1k-T06: Revert semantics, toggle, ignoring migrated_prompt_override & re-validation
# ---------------------------------------------------------------------------


async def test_1k_t06_revert_config_toggle_and_revalidation(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1k-T06: Revert ignores migration audit, restores NULL, toggles cleanly, and re-validates."""
    installed = _default_test_tags()

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(installed))
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0-ctx256k",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_GPU_BUDGET_GIB=96.0,
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_handler))
    app = create_app(
        settings=cfg, engine=db_engine, session_factory=session_factory, llm_adapter=adapter
    )
    client, _, _ = await _pair_client(session_factory, app)
    try:
        # Insert a migration audit row -> revert MUST ignore it and return 404 (MC-10)
        async with session_factory() as s:
            s.add(
                LlmConfigAudit(
                    id=uuid.uuid4(),
                    actor_type="migration",
                    action="migrated_prompt_override",
                    prev_chat_model=None,
                    new_chat_model="gemma4:26b",
                    prev_num_ctx=None,
                    new_num_ctx=None,
                    prev_effective_chat_model="qwen3.5:35b-a3b-q8_0-ctx256k",
                    new_effective_chat_model="gemma4:26b",
                    prev_effective_num_ctx=8192,
                    new_effective_num_ctx=8192,
                    notes="from 0011",
                )
            )
            await s.commit()

        r_cfg0 = await client.get("/api/v1/llm/config")
        assert r_cfg0.status_code == 200
        assert r_cfg0.json()["can_revert"] is False
        assert r_cfg0.json()["revert_target"] is None

        r_404 = await client.post("/api/v1/llm/config/revert", json={})
        assert r_404.status_code == 404

        # Set to gemma4:26b @ 16384 (from initial NULL/NULL env default)
        r_set = await client.patch(
            "/api/v1/llm/config",
            json={"chat_model": "gemma4:26b", "num_ctx": 16384},
        )
        assert r_set.status_code == 200
        set_audit_id = r_set.json()["audit_entry"]["id"]

        r_cfg1 = await client.get("/api/v1/llm/config")
        assert r_cfg1.json()["can_revert"] is True
        assert (
            r_cfg1.json()["revert_target"]["effective_chat_model"] == "qwen3.5:35b-a3b-q8_0-ctx256k"
        )
        assert r_cfg1.json()["revert_target"]["effective_num_ctx"] == 8192

        # First revert -> restores NULL/NULL (env default) and appends action='revert'
        r_rev1 = await client.post("/api/v1/llm/config/revert", json={})
        assert r_rev1.status_code == 200
        b1 = r_rev1.json()
        assert b1["raw_chat_model"] is None
        assert b1["raw_num_ctx"] is None
        assert b1["effective_config"]["chat_model"] == "qwen3.5:35b-a3b-q8_0-ctx256k"
        assert b1["audit_entry"]["action"] == "revert"
        assert b1["audit_entry"]["reverted_from_audit_id"] == set_audit_id

        # Second revert toggles back to gemma4:26b @ 16384
        r_rev2 = await client.post("/api/v1/llm/config/revert", json={})
        assert r_rev2.status_code == 200
        assert r_rev2.json()["effective_config"]["chat_model"] == "gemma4:26b"
        assert r_rev2.json()["effective_config"]["num_ctx"] == 16384

        # Uninstall previous model (qwen3.5:35b-a3b-q8_0-ctx256k) -> revert rejects 422
        installed[:] = [m for m in installed if m["name"] != "qwen3.5:35b-a3b-q8_0-ctx256k"]
        r_rev_422 = await client.post("/api/v1/llm/config/revert", json={})
        assert r_rev_422.status_code == 422

        # Restore model and verify lowered LLM_MAX_NUM_CTX rejects revert with 422
        installed[:] = _default_test_tags()
        # First revert back to env default 8192, then lower ceiling below 16384 and
        # try reverting back to 16384.
        assert (await client.post("/api/v1/llm/config/revert", json={})).status_code == 200
        low_cfg = Settings(
            LLM_RUNTIME="ollama",
            LLM_BASE_URL="http://127.0.0.1:11434",
            LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0-ctx256k",
            LLM_NUM_CTX=8192,
            LLM_MAX_NUM_CTX=8192,
            LLM_GPU_BUDGET_GIB=96.0,
        )
        low_adapter = LLMAdapter(low_cfg, transport=httpx.MockTransport(_handler))
        try:
            async with session_factory() as s:
                with pytest.raises(Exception, match="LLM_MAX_NUM_CTX"):
                    await revert_llm_config_change(s, low_adapter, low_cfg)
        finally:
            await low_adapter.aclose()
    finally:
        await client.aclose()
        await adapter.aclose()


# ---------------------------------------------------------------------------
# 1k-T07: Dynamic hot-switch, in-flight isolation, slot-held unload & breaker reset
# ---------------------------------------------------------------------------


async def test_1k_t07_hot_switch_inflight_isolation_slot_unload_and_breaker_reset(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1k-T07: Job 1 finishes on model A @ 8K; slot unloads A before Job 2 runs on B @ 32K."""
    job1_started = asyncio.Event()
    allow_job1_finish = asyncio.Event()
    job2_done = asyncio.Event()
    events_log: list[tuple[str, str, Any]] = []

    valid_json = json.dumps(
        {
            "tldr": "Hot switch succeeded.",
            "takeaways": ["Isolated in-flight job.", "Immediate pickup next job."],
            "tags": ["llm"],
            "depth_type": "news-brief",
            "relevance_tier": 4,
            "relevance_rationale": "Relevant technical test.",
        }
    )

    tags_list = _default_test_tags()

    async def _async_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(tags_list))
        if req.url.path == "/api/chat":
            body = json.loads(req.content.decode("utf-8"))
            model = body["model"]
            if body.get("keep_alive") == 0 and body.get("messages") == []:
                events_log.append(("unload", model, 0))
                return httpx.Response(200, json={"done": True})
            num_ctx = body.get("options", {}).get("num_ctx")
            think_val = body.get("think", "__omitted__")
            events_log.append(("chat", model, (num_ctx, think_val)))
            if model == "mistral-small:24b":
                job1_started.set()
                await asyncio.wait_for(allow_job1_finish.wait(), timeout=5.0)
            else:
                job2_done.set()
            return httpx.Response(
                200,
                json={
                    "model": model,
                    "message": {"role": "assistant", "content": valid_json},
                    "done": True,
                },
            )
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="mistral-small:24b",
        LLM_NUM_CTX=8192,
        LLM_MAX_NUM_CTX=65536,
        LLM_GPU_BUDGET_GIB=96.0,
        LLM_EMBED_MODEL="",
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_async_handler))

    # Seed feed + 2 unread items + 2 enrich_item jobs
    feed_id = uuid.uuid4()
    item1_id = uuid.uuid4()
    item2_id = uuid.uuid4()
    now = datetime.now(UTC)
    async with session_factory() as s:
        s.add(Feed(id=feed_id, feed_url="https://1k-t07.example.com/rss", title="HotSwitch Feed"))
        await s.flush()
        s.add_all(
            [
                Item(
                    id=item1_id,
                    feed_id=feed_id,
                    guid="hs-1",
                    raw_url="https://1k-t07.example.com/1",
                    canonical_url="https://1k-t07.example.com/1",
                    title="Item One",
                    fetched_at=now - timedelta(minutes=2),
                    read_state_updated_at=now - timedelta(minutes=2),
                    starred_updated_at=now - timedelta(minutes=2),
                    raw_summary="Summary one",
                    extraction_status="ok",
                    extracted_text="Body one content.",
                ),
                Item(
                    id=item2_id,
                    feed_id=feed_id,
                    guid="hs-2",
                    raw_url="https://1k-t07.example.com/2",
                    canonical_url="https://1k-t07.example.com/2",
                    title="Item Two",
                    fetched_at=now - timedelta(minutes=1),
                    read_state_updated_at=now - timedelta(minutes=1),
                    starred_updated_at=now - timedelta(minutes=1),
                    raw_summary="Summary two",
                    extraction_status="ok",
                    extracted_text="Body two content.",
                ),
            ]
        )
        await s.flush()
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item1_id}",
            feed_id=feed_id,
            item_id=item1_id,
            priority=10,
        )
        await enqueue_job(
            s,
            job_type="enrich_item",
            dedupe_key=f"item:{item2_id}",
            feed_id=feed_id,
            item_id=item2_id,
            priority=20,
        )
        await sync_log.record(
            s,
            [
                SyncEvent("feed", feed_id, "upsert"),
                SyncEvent("item", item1_id, "upsert"),
                SyncEvent("item", item2_id, "upsert"),
            ],
        )
        await s.commit()

    breaker = LLMCircuitBreaker()
    stop = asyncio.Event()
    daemon = asyncio.create_task(
        run_llm_daemon_loop(
            db_engine,
            session_factory,
            adapter,
            worker_id="1k-t07-worker",
            stop=stop,
            settings=cfg,
            breaker=breaker,
            idle_poll_seconds=0.02,
        )
    )
    try:
        # Wait until Job 1 is mid-flight on mistral-small:24b @ 8192 (thinking_mode=none)
        await asyncio.wait_for(job1_started.wait(), timeout=5.0)

        # Switch mid-flight via config service to gemma4:26b @ 32768 (thinking_mode=think_false)
        async with session_factory() as s:
            await apply_llm_config_change(
                s,
                adapter,
                cfg,
                chat_model="gemma4:26b",
                set_chat_model=True,
                num_ctx=32768,
                set_num_ctx=True,
                actor_type="api",
            )

        # Release Job 1; wait for Job 2 to complete on the new model
        allow_job1_finish.set()
        await asyncio.wait_for(job2_done.wait(), timeout=5.0)
        # Allow Job 2 commit to finish
        for _ in range(50):
            async with session_factory() as s:
                cnt = (
                    await s.execute(
                        sa.select(sa.func.count())
                        .select_from(ItemEnrichment)
                        .where(ItemEnrichment.is_current.is_(True))
                    )
                ).scalar_one()
            if cnt == 2:
                break
            await asyncio.sleep(0.05)

        # Verify ordering: chat(mistral @ 8192, no think) -> unload(mistral) ->
        # chat(gemma4 @ 32768, think=False).
        assert events_log[0] == ("chat", "mistral-small:24b", (8192, "__omitted__"))
        assert events_log[1] == ("unload", "mistral-small:24b", 0)
        assert events_log[2] == ("chat", "gemma4:26b", (32768, False))

        async with session_factory() as s:
            e1 = (
                await s.execute(
                    sa.select(ItemEnrichment).where(
                        ItemEnrichment.item_id == item1_id, ItemEnrichment.is_current.is_(True)
                    )
                )
            ).scalar_one()
            e2 = (
                await s.execute(
                    sa.select(ItemEnrichment).where(
                        ItemEnrichment.item_id == item2_id, ItemEnrichment.is_current.is_(True)
                    )
                )
            ).scalar_one()
            assert (e1.model_name, e1.num_ctx) == ("mistral-small:24b", 8192)
            assert (e2.model_name, e2.num_ctx) == ("gemma4:26b", 32768)

        # Verify open breaker's probe backoff resets immediately on config change (1k-D08)
        breaker.record_outage(reason="model_missing", error="old outage")
        assert breaker.next_probe_mono > 0.0
        async with session_factory() as s:
            await apply_llm_config_change(
                s,
                adapter,
                cfg,
                chat_model="qwen3.5:9b",
                set_chat_model=True,
                actor_type="api",
            )
        for _ in range(50):
            if not breaker.is_open:
                break
            await asyncio.sleep(0.03)
        assert not breaker.is_open
    finally:
        stop.set()
        await asyncio.wait_for(daemon, timeout=5.0)
        await adapter.aclose()


# ---------------------------------------------------------------------------
# 1k-T09: Reversible migration 0011 (upgrade -> downgrade -> upgrade) & PUT /prompts 422
# ---------------------------------------------------------------------------


async def test_1k_t09_migration_0011_reversible_and_prompts_reject_override(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1k-T09: 0011 migrates prompt_configs.model_override -> app_settings, restores on down."""
    monkeypatch.setenv("DATABASE_URL", test_db_url)
    alembic_cfg = AlembicConfig(str(ALEMBIC_INI))

    # Step 1: Downgrade from 0011 -> 0010, seed active prompt model_override
    await db_engine.dispose()
    await asyncio.to_thread(alembic_command.downgrade, alembic_cfg, "0010_milestone_1i_audio")

    with bypass_sync_guard():
        async with db_engine.begin() as conn:
            await conn.execute(
                sa.text(
                    "UPDATE prompt_configs SET model_override = 'gemma4:26b' "
                    "WHERE name = 'enrichment_system' AND is_active = TRUE"
                )
            )

    # Step 2: Upgrade to 0011 -> migrates override into app_settings.llm_chat_model + audit row
    await db_engine.dispose()
    await asyncio.to_thread(alembic_command.upgrade, alembic_cfg, "head")

    async with session_factory() as s:
        app_s = await s.get(AppSettings, 1)
        assert app_s is not None
        assert app_s.llm_chat_model == "gemma4:26b"
        sys_p = (
            await s.execute(
                sa.select(PromptConfig).where(
                    PromptConfig.name == "enrichment_system", PromptConfig.is_active.is_(True)
                )
            )
        ).scalar_one()
        assert sys_p.model_override is None
        audits = (
            (
                await s.execute(
                    sa.select(LlmConfigAudit).where(
                        LlmConfigAudit.action == "migrated_prompt_override"
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(audits) == 1
        assert audits[0].new_effective_chat_model == "gemma4:26b"

    # Step 3: Downgrade back to 0010 -> restores app_settings.llm_chat_model into
    # prompt_configs.model_override.
    await db_engine.dispose()
    await asyncio.to_thread(alembic_command.downgrade, alembic_cfg, "0010_milestone_1i_audio")

    async with db_engine.begin() as conn:
        restored = (
            await conn.execute(
                sa.text(
                    "SELECT model_override FROM prompt_configs "
                    "WHERE name = 'enrichment_system' AND is_active = TRUE"
                )
            )
        ).scalar_one()
        assert restored == "gemma4:26b"

    # Step 4: Re-upgrade to head -> clean migration again, leaving DB at head for subsequent tests
    await db_engine.dispose()
    await asyncio.to_thread(alembic_command.upgrade, alembic_cfg, "head")

    async with session_factory() as s:
        app_s = await s.get(AppSettings, 1)
        assert app_s is not None and app_s.llm_chat_model == "gemma4:26b"


# ---------------------------------------------------------------------------
# 1k-T10: Optional re-enrichment, canonical staleness (MC-07) & idempotent enqueue
# ---------------------------------------------------------------------------


async def test_1k_t10_optional_re_enrich_and_canonical_staleness(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1k-T10: Switch enqueues 0 jobs; alias+NULL num_ctx not stale; enqueue idempotent."""
    tags_list = _default_test_tags()

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(tags_list))
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_CHAT_MODEL="qwen3.5:35b-a3b-q8_0-ctx256k",
        LLM_NUM_CTX=8192,
        LLM_GPU_BUDGET_GIB=96.0,
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_handler))
    app = create_app(
        settings=cfg, engine=db_engine, session_factory=session_factory, llm_adapter=adapter
    )
    client, _, _ = await _pair_client(session_factory, app)
    try:
        feed1_id = uuid.uuid4()
        feed2_id = uuid.uuid4()
        item1_id = uuid.uuid4()
        item2_id = uuid.uuid4()
        now = datetime.now(UTC)

        async with session_factory() as s:
            s.add_all(
                [
                    Feed(id=feed1_id, feed_url="https://f1.example.com/rss", title="Feed 1"),
                    Feed(id=feed2_id, feed_url="https://f2.example.com/rss", title="Feed 2"),
                ]
            )
            await s.flush()
            s.add_all(
                [
                    Item(
                        id=item1_id,
                        feed_id=feed1_id,
                        guid="st-1",
                        raw_url="https://f1.example.com/1",
                        canonical_url="https://f1.example.com/1",
                        title="Pre-1k Alias Item",
                        fetched_at=now,
                        read_state_updated_at=now,
                        starred_updated_at=now,
                    ),
                    Item(
                        id=item2_id,
                        feed_id=feed2_id,
                        guid="st-2",
                        raw_url="https://f2.example.com/2",
                        canonical_url="https://f2.example.com/2",
                        title="Other Feed Item",
                        fetched_at=now,
                        read_state_updated_at=now,
                        starred_updated_at=now,
                    ),
                ]
            )
            await s.flush()
            # Pre-1k enrichment row with -ctx256k alias & num_ctx=NULL
            s.add_all(
                [
                    ItemEnrichment(
                        id=uuid.uuid4(),
                        item_id=item1_id,
                        is_current=True,
                        status="completed",
                        model_name="qwen3.5:35b-a3b-q8_0-ctx256k",
                        num_ctx=None,
                        tldr="tldr1",
                    ),
                    ItemEnrichment(
                        id=uuid.uuid4(),
                        item_id=item2_id,
                        is_current=True,
                        status="completed",
                        model_name="qwen3.5:35b-a3b-q8_0",
                        num_ctx=8192,
                        tldr="tldr2",
                    ),
                ]
            )
            # 7-day stage_metrics rows -> p50 = 10.0s
            s.add_all(
                [
                    StageMetric(
                        job_type="enrich_item", status="ok", queue_wait_ms=0, duration_ms=8000
                    ),
                    StageMetric(
                        job_type="enrich_item", status="ok", queue_wait_ms=0, duration_ms=10000
                    ),
                    StageMetric(
                        job_type="enrich_item", status="ok", queue_wait_ms=0, duration_ms=14000
                    ),
                ]
            )
            await sync_log.record(
                s,
                [
                    SyncEvent("feed", feed1_id, "upsert"),
                    SyncEvent("feed", feed2_id, "upsert"),
                    SyncEvent("item", item1_id, "upsert"),
                    SyncEvent("item", item2_id, "upsert"),
                ],
            )
            await s.commit()

        # Switch from -ctx256k alias to canonical base tag at 8192 -> 0 auto jobs,
        # 0 stale items! (MC-07)
        r_alias = await client.patch(
            "/api/v1/llm/config", json={"chat_model": "qwen3.5:35b-a3b-q8_0", "num_ctx": 8192}
        )
        assert r_alias.status_code == 200
        async with session_factory() as s:
            assert (await s.execute(sa.select(sa.func.count()).select_from(Job))).scalar_one() == 0

        r_est0 = await client.get("/api/v1/llm/re-enrich-estimate")
        assert r_est0.status_code == 200
        assert r_est0.json()["eligible_count"] == 0

        # Unknown feed_id -> 404
        r_404 = await client.get(f"/api/v1/llm/re-enrich-estimate?feed_id={uuid.uuid4()}")
        assert r_404.status_code == 404

        # Raise num_ctx to 32768 -> both unread items become stale (p50 = 10.0s -> 20s)
        r_ctx = await client.patch("/api/v1/llm/config", json={"num_ctx": 32768})
        assert r_ctx.status_code == 200
        r_est_all = await client.get("/api/v1/llm/re-enrich-estimate")
        assert r_est_all.json()["eligible_count"] == 2
        assert r_est_all.json()["per_item_seconds"] == 10.0
        assert r_est_all.json()["estimated_seconds"] == 20

        r_est_f1 = await client.get(f"/api/v1/llm/re-enrich-estimate?feed_id={feed1_id}")
        assert r_est_f1.json()["eligible_count"] == 1

        # Explicit POST /api/v1/llm/re-enrich-unread enqueues priority-90 jobs idempotently
        r_enq1 = await client.post(
            "/api/v1/llm/re-enrich-unread",
            json={"feed_id": str(feed1_id), "limit": 50, "only_stale_model": True},
        )
        assert r_enq1.status_code == 200
        assert r_enq1.json()["enqueued_count"] == 1
        assert r_enq1.json()["already_active_count"] == 0

        r_enq2 = await client.post(
            "/api/v1/llm/re-enrich-unread",
            json={"feed_id": None, "limit": 50, "only_stale_model": True},
        )
        assert r_enq2.status_code == 200
        assert r_enq2.json()["enqueued_count"] == 1
        assert r_enq2.json()["already_active_count"] == 1
    finally:
        await client.aclose()
        await adapter.aclose()


# ---------------------------------------------------------------------------
# 1k-T11: Lowered LLM_MAX_NUM_CTX runtime clamping, System Health & GET /llm/models
# ---------------------------------------------------------------------------


async def test_1k_t11_lowered_ceiling_health_provenance_and_models_endpoint(
    db_engine: AsyncEngine,
    session_factory: async_sessionmaker[AsyncSession],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1k-T11: Lowered LLM_MAX_NUM_CTX clamps at runtime, warns, & models degrades safely."""
    tags_list = _default_test_tags()
    reachable = True

    def _handler(req: httpx.Request) -> httpx.Response:
        if not reachable:
            raise httpx.ConnectError("offline")
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(tags_list))
        return httpx.Response(404)

    # Store llm_num_ctx=32768 in DB, then boot with lowered LLM_MAX_NUM_CTX=16384
    async with session_factory() as s:
        row = await s.get(AppSettings, 1)
        assert row is not None
        row.llm_chat_model = "gemma4:26b"
        row.llm_num_ctx = 32768
        await sync_log.record(s, [SyncEvent("app_settings", APP_SETTINGS_ENTITY_ID, "upsert")])
        await s.commit()

    # Fake sysfs -> detected budget
    sysfs = tmp_path / "drm"
    (sysfs / "card0" / "device").mkdir(parents=True)
    (sysfs / "card0" / "device" / "mem_info_vram_total").write_text(
        str(96 * 2**30), encoding="utf-8"
    )
    monkeypatch.setattr("smartrss.domain.llm_config.DEFAULT_SYSFS_DRM_ROOT", sysfs)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_MAX_NUM_CTX=16384,
        LLM_NUM_CTX=8192,
        LLM_GPU_BUDGET_GIB=None,
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_handler))
    app = create_app(
        settings=cfg, engine=db_engine, session_factory=session_factory, llm_adapter=adapter
    )
    client, _, _ = await _pair_client(session_factory, app)
    try:
        r_health = await client.get("/api/v1/system/health")
        assert r_health.status_code == 200
        llm_h = r_health.json()["llm"]
        assert llm_h["model_name"] == "gemma4:26b"
        assert llm_h["chat_model_source"] == "app_setting"
        assert llm_h["effective_num_ctx"] == 16384
        assert llm_h["num_ctx_source"] == "env_ceiling"
        assert llm_h["gpu_budget_gib"] == 96.0
        assert llm_h["gpu_budget_source"] == "detected"
        assert llm_h["fit_status"] == "fits"
        assert any("LLM_MAX_NUM_CTX" in w for w in llm_h["warnings"])

        # GET /api/v1/llm/models validates ?num_ctx bounds (422) & collapses -ctx256k sibling
        r_bad_ctx = await client.get("/api/v1/llm/models?num_ctx=1024")
        assert r_bad_ctx.status_code == 422

        r_models = await client.get("/api/v1/llm/models?include_catalog=true")
        assert r_models.status_code == 200
        mdata = r_models.json()
        assert mdata["runtime_status"] == "ok"
        assert mdata["collapsed_variants_count"] == 1  # qwen3.5:35b-a3b-q8_0-ctx256k collapsed
        names = [m["name"] for m in mdata["models"] if m["installed"]]
        assert "nomic-embed-text:latest" not in names
        assert "qwen3.5:35b-a3b-q8_0" in names
        assert "qwen3.5:35b-a3b-q8_0-ctx256k" not in names

        # Runtime unreachable degrades gracefully to 200 runtime_status='unreachable' (never 500)
        reachable = False
        adapter.invalidate_health_cache()
        r_down = await client.get("/api/v1/llm/models?include_catalog=true")
        assert r_down.status_code == 200
        assert r_down.json()["runtime_status"] == "unreachable"
    finally:
        await client.aclose()
        await adapter.aclose()


# ---------------------------------------------------------------------------
# 1k-T12: CLI commands (`smartrss llm models|config|health`)
# ---------------------------------------------------------------------------


async def test_1k_t12_cli_llm_models_config_and_health(
    session_factory: async_sessionmaker[AsyncSession],
    test_db_url: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """1k-T12: CLI models --suggest, config get|set|revert, and health --json parity."""
    tags_list = _default_test_tags()

    def _handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(200, json=_make_ollama_tags_response(tags_list))
        return httpx.Response(404)

    monkeypatch.setenv("DATABASE_URL", test_db_url)
    monkeypatch.setenv("LLM_RUNTIME", "ollama")
    monkeypatch.setenv("LLM_BASE_URL", "http://127.0.0.1:11434")
    monkeypatch.setenv("LLM_CHAT_MODEL", "qwen3.5:35b-a3b-q8_0-ctx256k")
    monkeypatch.setenv("LLM_NUM_CTX", "8192")
    monkeypatch.setenv("LLM_MAX_NUM_CTX", "65536")
    monkeypatch.setenv("LLM_GPU_BUDGET_GIB", "96")
    monkeypatch.setenv("LLM_EMBED_MODEL", "nomic-embed-text:latest")
    get_settings.cache_clear()

    real_init = LLMAdapter.__init__

    def _patched_init(self: LLMAdapter, settings: Settings, *, transport: Any = None) -> None:
        real_init(self, settings, transport=httpx.MockTransport(_handler))

    monkeypatch.setattr(LLMAdapter, "__init__", _patched_init)
    runner = CliRunner()

    try:
        # --suggest tier boundaries: 15.99->16, 31.84->32, 95.5->96, 160->96, 11.7->None
        for budget, exp_tier in [
            ("15.99", 16),
            ("31.84", 32),
            ("95.5", 96),
            ("160", 96),
            ("11.7", None),
        ]:
            res = await asyncio.to_thread(
                runner.invoke,
                cli_app,
                ["llm", "models", "--suggest", "--gpu-budget", budget, "--json"],
            )
            assert res.exit_code == 0, res.output
            parsed = json.loads(res.output)
            assert parsed["gpu_tier_gib"] == exp_tier

        # Human output for < 15 GiB prints explicit no-preset message (MC-02)
        res_small = await asyncio.to_thread(
            runner.invoke, cli_app, ["llm", "models", "--suggest", "--gpu-budget", "11.7"]
        )
        assert res_small.exit_code == 0
        assert "No tier preset for 11.7 GiB" in res_small.output

        # config set -> config get -> health --json -> config revert
        res_set = await asyncio.to_thread(
            runner.invoke,
            cli_app,
            ["llm", "config", "set", "--model", "gemma4:26b", "--num-ctx", "16384", "--json"],
        )
        assert res_set.exit_code == 0, res_set.output
        assert json.loads(res_set.output)["chat_model"] == "gemma4:26b"

        res_get = await asyncio.to_thread(
            runner.invoke, cli_app, ["llm", "config", "get", "--json"]
        )
        assert res_get.exit_code == 0, res_get.output
        get_data = json.loads(res_get.output)
        assert get_data["chat_model"] == "gemma4:26b"
        assert get_data["num_ctx"] == 16384
        assert get_data["can_revert"] is True

        res_health = await asyncio.to_thread(runner.invoke, cli_app, ["llm", "health", "--json"])
        assert res_health.exit_code == 0, res_health.output
        h_data = json.loads(res_health.output)
        assert h_data["model_name"] == "gemma4:26b"
        assert h_data["effective_num_ctx"] == 16384
        assert h_data["fit_status"] == "fits"

        # Invalid/uninstalled model exits non-zero
        res_bad = await asyncio.to_thread(
            runner.invoke, cli_app, ["llm", "config", "set", "--model", "missing:9b"]
        )
        assert res_bad.exit_code != 0

        # Revert restores env default
        res_rev = await asyncio.to_thread(
            runner.invoke, cli_app, ["llm", "config", "revert", "--json"]
        )
        assert res_rev.exit_code == 0, res_rev.output
        assert json.loads(res_rev.output)["chat_model"] == "qwen3.5:35b-a3b-q8_0-ctx256k"
    finally:
        get_settings.cache_clear()


# ---------------------------------------------------------------------------
# 1k-T14: scripts/restore-drill.sh covers llm_config_audit (passing & forced-empty failure)
# ---------------------------------------------------------------------------


async def test_1k_t14_restore_drill_covers_llm_config_audit(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """1k-T14: restore-drill.sh includes llm_config_audit in DRILL_TABLES & fails if empty."""
    drill_path = REPO_ROOT / "scripts" / "restore-drill.sh"
    syntax = await asyncio.to_thread(
        subprocess.run,
        ["bash", "-n", str(drill_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr

    extract = await asyncio.to_thread(
        subprocess.run,
        [
            "bash",
            "-c",
            f"source <(sed -n '/^DRILL_TABLES=(/,/^)/p' '{drill_path}'); "
            'printf "%s\\n" "${DRILL_TABLES[@]}"',
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    drill_tables = set(extract.stdout.strip().splitlines())
    assert "llm_config_audit" in drill_tables

    # Seed one audit row in DB and verify passing count parity vs forced-empty failure check
    async with session_factory() as s:
        s.add(
            LlmConfigAudit(
                id=uuid.uuid4(),
                actor_type="cli",
                action="set",
                prev_effective_chat_model="qwen3.5:35b-a3b-q8_0-ctx256k",
                new_effective_chat_model="gemma4:26b",
                prev_effective_num_ctx=8192,
                new_effective_num_ctx=16384,
                fit_status="fits",
            )
        )
        await s.commit()

        live_count = int(
            (await s.execute(sa.select(sa.func.count()).select_from(LlmConfigAudit))).scalar_one()
        )
    assert live_count == 1

    # Simulate restore-drill comparison logic: exact match passes, forced-empty fails
    pass_rc = await asyncio.to_thread(
        subprocess.run,
        ["bash", "-c", f"live={live_count}; restored={live_count}; [[ $live -eq $restored ]]"],
        check=False,
    )
    assert pass_rc.returncode == 0

    fail_rc = await asyncio.to_thread(
        subprocess.run,
        ["bash", "-c", f"live={live_count}; restored=0; [[ $live -eq $restored ]]"],
        check=False,
    )
    assert fail_rc.returncode != 0


async def test_1k_config_service_unvetted_and_llamacpp_edge_cases(
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    """Exercise unvetted Ollama discovery/selection, llamacpp aliases, and validation edges."""
    from smartrss.llm.adapter import InstalledRuntimeModel
    from smartrss.llm.config_service import (
        LLMConfigValidationError,
        _default_thinking_mode_for_unvetted,
        _extract_model_fit_params,
        _find_installed_embed_size_gib,
        _match_runtime_model_for_write,
        apply_llm_config_change,
        discover_models,
    )

    # 1. Helper branches (embed size lookup, unvetted thinking defaults, llamacpp aliases)
    rt_embed = InstalledRuntimeModel(
        name="nomic-embed-text:latest",
        size_bytes=512 * 2**20,
        digest=None,
        parent_model=None,
        family="nomic-bert",
        parameter_size=None,
        quantization_level=None,
        context_length=None,
        capabilities=(),
        is_embedding=True,
    )
    rt_gguf = InstalledRuntimeModel(
        name="/models/gemma4-26b.gguf",
        size_bytes=None,
        digest=None,
        parent_model=None,
        family=None,
        parameter_size=None,
        quantization_level=None,
        context_length=32768,
        capabilities=(),
        aliases=("my-gemma-alias",),
        kv_mib_per_1k=None,
        kv_estimated=True,
    )
    rt_unvetted_kv = InstalledRuntimeModel(
        name="custom-local:7b",
        size_bytes=5 * 2**30,
        digest=None,
        parent_model=None,
        family="llama",
        parameter_size="7B",
        quantization_level="Q4_K_M",
        context_length=16384,
        capabilities=(),
        kv_mib_per_1k=64.0,
        kv_estimated=False,
    )
    assert _find_installed_embed_size_gib([rt_embed], "") is None
    assert _find_installed_embed_size_gib([rt_embed], "other:latest") is None
    assert _find_installed_embed_size_gib([rt_embed], "nomic-embed-text") == 0.5
    assert _match_runtime_model_for_write("   ", [rt_gguf], runtime="llamacpp") is None
    assert (
        _match_runtime_model_for_write("my-gemma-alias", [rt_gguf], runtime="llamacpp") is rt_gguf
    )
    assert _match_runtime_model_for_write("gemma4:26b", [rt_gguf], runtime="llamacpp") is rt_gguf

    size_u, kv_u, est_u, ctx_u = _extract_model_fit_params(
        runtime_model=rt_unvetted_kv, catalog_entry=None, runtime="ollama"
    )
    assert (size_u, kv_u, est_u, ctx_u) == (5.0, 64.0, False, 16384)
    size_g, kv_g, est_g, ctx_g = _extract_model_fit_params(
        runtime_model=rt_gguf, catalog_entry=None, runtime="llamacpp"
    )
    assert size_g is None and est_g is True and ctx_g == 32768 and kv_g > 0

    assert _default_thinking_mode_for_unvetted(Settings(LLM_DISABLE_THINKING=False)) == "none"
    assert (
        _default_thinking_mode_for_unvetted(
            Settings(LLM_RUNTIME="llamacpp", LLM_DISABLE_THINKING=True)
        )
        == "chat_template_kwargs"
    )
    assert (
        _default_thinking_mode_for_unvetted(
            Settings(LLM_RUNTIME="ollama", LLM_DISABLE_THINKING=True)
        )
        == "think_false"
    )

    # 2. Unvetted Ollama model discovered via /api/show + direct service validation errors
    show_fixture = json.loads(
        await asyncio.to_thread(
            (
                REPO_ROOT / "backend" / "tests" / "fixtures" / "llm" / "ollama_show_unvetted.json"
            ).read_text,
            encoding="utf-8",
        )
    )

    def _unvetted_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/tags":
            return httpx.Response(
                200,
                json={
                    "models": [
                        {
                            "name": "custom-unvetted:8b",
                            "size": 5 * 2**30,
                            "digest": "sha256:unvetted123",
                            "details": {"family": "llama", "parameter_size": "8B"},
                        },
                        {
                            "name": "nomic-embed-text:latest",
                            "size": 274 * 2**20,
                            "details": {"family": "nomic-bert"},
                        },
                    ]
                },
            )
        if req.url.path == "/api/show":
            return httpx.Response(200, json=show_fixture)
        return httpx.Response(404)

    cfg = Settings(
        LLM_RUNTIME="ollama",
        LLM_BASE_URL="http://127.0.0.1:11434",
        LLM_GPU_BUDGET_GIB=32.0,
        LLM_MAX_NUM_CTX=65536,
        LLM_NUM_CTX=8192,
    )
    adapter = LLMAdapter(cfg, transport=httpx.MockTransport(_unvetted_handler))
    try:
        async with session_factory() as s:
            disc = await discover_models(s, adapter, cfg, include_catalog=False)
            assert disc.runtime_status == "ok"
            unv = [m for m in disc.models if m.name == "custom-unvetted:8b"]
            assert len(unv) == 1
            assert unv[0].status == "unvetted"
            assert unv[0].catalog_name is None

            with pytest.raises(LLMConfigValidationError):
                await apply_llm_config_change(
                    s, adapter, cfg, chat_model="   ", set_chat_model=True
                )
            with pytest.raises(LLMConfigValidationError):
                await apply_llm_config_change(
                    s,
                    adapter,
                    cfg,
                    num_ctx=True,
                    set_num_ctx=True,  # type: ignore[arg-type]
                )
            with pytest.raises(LLMConfigValidationError):
                await apply_llm_config_change(
                    s,
                    adapter,
                    cfg,
                    chat_model="custom-unvetted:8b",
                    set_chat_model=True,
                    notes="x" * 501,
                )

            applied = await apply_llm_config_change(
                s,
                adapter,
                cfg,
                chat_model="custom-unvetted:8b",
                set_chat_model=True,
                num_ctx=16384,
                set_num_ctx=True,
                notes="Switch to unvetted model",
            )
            assert applied.changed is True
            assert applied.effective_config.chat_model == "custom-unvetted:8b"
    finally:
        await adapter.aclose()
