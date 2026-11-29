"""Unit tests for the zone model gateway bearer key.

The SFU zone model gateway (OpenAI-compatible) rejects calls without
``Authorization: Bearer <key>``. The key is delivered as a mounted secret file
(``LLM_API_KEY_FILE``); the worker reads it and hands it to ``LLMClient``.

Pinned here:

* ``Settings.llm_api_key_file`` exists and defaults to ``""``.
* ``LLMClient(api_key=...)`` puts the header on EVERY request (chat, embed,
  native chat), including when an ``http_client`` is injected.
* No key (None / empty) means no ``Authorization`` header at all.
* The key never reaches a log record or ``repr``.
* ``read_api_key_file`` resolves the key, and fails loud without echoing
  file content.
* ``worker.main.startup`` passes the resolved key to ``LLMClient``.

All HTTP goes through ``httpx.MockTransport``; nothing touches a network.
"""

from __future__ import annotations

import importlib
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from src.pipeline.llm.client import LLMClient, LLMUnavailableError
from src.settings import Settings


def read_api_key_file(path: str) -> str | None:
    """Resolved lazily so a missing function fails the tests, not collection."""
    mod = importlib.import_module("src.pipeline.llm.client")
    result: str | None = mod.read_api_key_file(path)
    return result


BASE_URL = "http://gateway.zone.invalid/v1"
KEY = "sk-zone-4f9c1d7e-SECRETVALUE"


@pytest.fixture(autouse=True)
def _no_real_backoff_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(LLMClient, "_sleep_backoff", AsyncMock())


def _recording_transport(
    responses: list[httpx.Response],
) -> tuple[httpx.MockTransport, list[httpx.Request]]:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return responses[min(len(calls) - 1, len(responses) - 1)]

    return httpx.MockTransport(handler), calls


def _chat_ok() -> httpx.Response:
    return httpx.Response(200, json={"choices": [{"message": {"content": "hi"}}]})


def _native_ok() -> httpx.Response:
    return httpx.Response(200, json={"message": {"content": "hi"}})


def _embed_ok() -> httpx.Response:
    return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]})


def _client(
    transport: httpx.MockTransport,
    *,
    native_chat: bool = False,
    **kwargs: Any,
) -> LLMClient:
    return LLMClient(
        BASE_URL,
        "gen-model",
        "emb-model",
        native_chat=native_chat,
        http_client=httpx.AsyncClient(transport=transport),
        **kwargs,
    )


# ── Settings ────────────────────────────────────────────────────────────


def test_settings_llm_api_key_file_defaults_empty() -> None:
    assert Settings().llm_api_key_file == ""


def test_settings_llm_api_key_file_reads_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LLM_API_KEY_FILE", "/run/secrets/llm_key")
    assert Settings().llm_api_key_file == "/run/secrets/llm_key"


# ── Header on every request ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_chat_sends_bearer_header() -> None:
    transport, calls = _recording_transport([_chat_ok()])
    client = _client(transport, api_key=KEY)
    await client.chat([{"role": "user", "content": "x"}])
    assert len(calls) == 1
    assert calls[0].headers["Authorization"] == f"Bearer {KEY}"


@pytest.mark.asyncio
async def test_chat_json_mode_sends_bearer_header() -> None:
    transport, calls = _recording_transport([_chat_ok()])
    client = _client(transport, api_key=KEY)
    await client.chat([{"role": "user", "content": "x"}], json_mode=True)
    assert calls[0].headers["Authorization"] == f"Bearer {KEY}"


@pytest.mark.asyncio
async def test_embed_sends_bearer_header() -> None:
    transport, calls = _recording_transport([_embed_ok()])
    client = _client(transport, api_key=KEY)
    await client.embed(["hello"])
    assert calls[0].url.path.endswith("/embeddings")
    assert calls[0].headers["Authorization"] == f"Bearer {KEY}"


@pytest.mark.asyncio
async def test_native_chat_sends_bearer_header() -> None:
    transport, calls = _recording_transport([_native_ok()])
    client = _client(transport, native_chat=True, api_key=KEY)
    await client.chat([{"role": "user", "content": "x"}])
    assert calls[0].url.path == "/api/chat"
    assert calls[0].headers["Authorization"] == f"Bearer {KEY}"


@pytest.mark.asyncio
async def test_every_retry_attempt_carries_the_header() -> None:
    transport, calls = _recording_transport(
        [httpx.Response(503, text="busy"), _chat_ok()]
    )
    client = _client(transport, api_key=KEY)
    await client.chat([{"role": "user", "content": "x"}])
    assert len(calls) == 2
    assert [c.headers.get("Authorization") for c in calls] == [f"Bearer {KEY}"] * 2


@pytest.mark.asyncio
async def test_header_is_per_request_on_injected_client() -> None:
    """The injected AsyncClient has no default headers; the header must come
    from the request, not from a client LLMClient built itself."""
    transport, calls = _recording_transport([_chat_ok()])
    http_client = httpx.AsyncClient(transport=transport)
    assert "Authorization" not in http_client.headers
    client = LLMClient(BASE_URL, "g", "e", api_key=KEY, http_client=http_client)
    await client.chat([{"role": "user", "content": "x"}])
    assert calls[0].headers["Authorization"] == f"Bearer {KEY}"


# ── No key, no header ───────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("api_key", [None, ""])
@pytest.mark.parametrize("native", [False, True])
async def test_no_authorization_header_without_a_key(
    api_key: str | None, native: bool
) -> None:
    transport, calls = _recording_transport([_native_ok() if native else _chat_ok()])
    client = _client(transport, native_chat=native, api_key=api_key)
    await client.chat([{"role": "user", "content": "x"}])
    assert "authorization" not in {k.lower() for k in calls[0].headers}


@pytest.mark.asyncio
async def test_no_authorization_header_on_embed_without_a_key() -> None:
    transport, calls = _recording_transport([_embed_ok()])
    client = _client(transport)
    await client.embed(["hello"])
    assert "authorization" not in {k.lower() for k in calls[0].headers}


# ── The key never leaks ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_key_never_appears_in_logs_across_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    transport, calls = _recording_transport(
        [httpx.Response(503, text="busy"), httpx.Response(500, text="boom")]
    )
    client = _client(transport, api_key=KEY, max_retries=1)
    with caplog.at_level(logging.DEBUG):
        with pytest.raises(LLMUnavailableError) as excinfo:
            await client.chat([{"role": "user", "content": "x"}])
    # Guard against a vacuous pass: the key was actually sent and logs exist.
    assert [c.headers.get("Authorization") for c in calls] == [f"Bearer {KEY}"] * 2
    assert caplog.records
    assert KEY not in str(excinfo.value)
    for record in caplog.records:
        assert KEY not in record.getMessage()
        assert KEY not in repr(record.args)
        assert KEY not in repr(record.__dict__)
        assert KEY not in (record.exc_text or "")


def test_key_not_in_repr_or_str() -> None:
    client = LLMClient(BASE_URL, "g", "e", api_key=KEY)
    assert KEY not in repr(client)
    assert KEY not in str(client)


# ── read_api_key_file ───────────────────────────────────────────────────


def test_read_api_key_file_empty_path_means_no_key() -> None:
    assert read_api_key_file("") is None


@pytest.mark.parametrize("suffix", ["", "\n", "\r\n", "  \n\n", "\t\r\n"])
def test_read_api_key_file_strips_whitespace(tmp_path: Path, suffix: str) -> None:
    f = tmp_path / "key"
    f.write_bytes(f"{KEY}{suffix}".encode())
    assert read_api_key_file(str(f)) == KEY


def test_read_api_key_file_strips_leading_whitespace(tmp_path: Path) -> None:
    f = tmp_path / "key"
    f.write_bytes(f"  \n{KEY}\r\n".encode())
    assert read_api_key_file(str(f)) == KEY


def test_read_api_key_file_missing_path_raises_naming_setting_and_path(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "does-not-exist"
    with pytest.raises(ValueError) as excinfo:
        read_api_key_file(str(missing))
    assert "LLM_API_KEY_FILE" in str(excinfo.value)
    assert str(missing) in str(excinfo.value)


@pytest.mark.parametrize("content", ["", "   ", "\n", "\r\n", " \t\r\n\n"])
def test_read_api_key_file_blank_file_raises(tmp_path: Path, content: str) -> None:
    f = tmp_path / "key"
    f.write_bytes(content.encode())
    with pytest.raises(ValueError) as excinfo:
        read_api_key_file(str(f))
    assert "LLM_API_KEY_FILE" in str(excinfo.value)
    assert str(f) in str(excinfo.value)


def test_read_api_key_file_errors_never_contain_content(tmp_path: Path) -> None:
    # A directory is "configured but unusable"; content-bearing errors must
    # not leak. Use a real key file path with a missing sibling too.
    f = tmp_path / "key"
    f.write_text(KEY)
    missing = tmp_path / "other"
    with pytest.raises(ValueError) as excinfo:
        read_api_key_file(str(missing))
    assert KEY not in str(excinfo.value)


# ── Worker wiring ───────────────────────────────────────────────────────


async def _run_startup(settings: Settings) -> MagicMock:
    from src.worker.main import startup

    llm_cls = MagicMock()
    with (
        patch("src.worker.main.get_settings", return_value=settings),
        patch(
            "src.worker.main.asyncpg.create_pool",
            AsyncMock(return_value=MagicMock()),
        ),
        patch("src.worker.main.init_schema", AsyncMock()),
        patch(
            "src.worker.main.AsyncGraphDatabase.driver",
            return_value=MagicMock(close=AsyncMock()),
        ),
        patch("src.worker.main.bootstrap_neo4j_schema", AsyncMock()),
        patch("src.worker.main.create_pool", AsyncMock()),
        patch("src.worker.main.LLMClient", llm_cls),
    ):
        await startup({})
    return llm_cls


@pytest.mark.asyncio
async def test_worker_startup_passes_key_from_file(tmp_path: Path) -> None:
    key_file = tmp_path / "llm_key"
    key_file.write_bytes(f"{KEY}\r\n".encode())
    settings = Settings(
        storage_dir=str(tmp_path),
        pii_key="a-real-secret-key",
        skill_hash_salt="a-real-salt",
        llm_api_key_file=str(key_file),
    )
    llm_cls = await _run_startup(settings)
    assert llm_cls.call_args.kwargs["api_key"] == KEY


@pytest.mark.asyncio
async def test_worker_startup_passes_none_without_key_file(tmp_path: Path) -> None:
    settings = Settings(
        storage_dir=str(tmp_path),
        pii_key="a-real-secret-key",
        skill_hash_salt="a-real-salt",
    )
    llm_cls = await _run_startup(settings)
    assert "api_key" in llm_cls.call_args.kwargs
    assert llm_cls.call_args.kwargs["api_key"] is None


@pytest.mark.asyncio
async def test_worker_startup_fails_loud_on_missing_key_file(tmp_path: Path) -> None:
    settings = Settings(
        storage_dir=str(tmp_path),
        pii_key="a-real-secret-key",
        skill_hash_salt="a-real-salt",
        llm_api_key_file=str(tmp_path / "nope"),
    )
    with pytest.raises(ValueError, match="LLM_API_KEY_FILE"):
        await _run_startup(settings)
