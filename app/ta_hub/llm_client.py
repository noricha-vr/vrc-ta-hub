"""LLM クライアント構築・モデル名正規化・DB 接続解放の共通ヘルパー。"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, TypeVar, overload

from django.db import connections
from openai import OpenAI

TClient = TypeVar("TClient")


def normalize_llm_model_name(model: str) -> str:
    """OpenRouter 等のモデル名から `:free` などの接尾辞を除去する。"""
    return model.split(":", 1)[0]


def close_db_connections_if_safe(
    *,
    close_connections: Callable[[], None] | None = None,
    connections_handler: Any = connections,
) -> bool:
    """transaction.atomic の外にいる場合だけ DB 接続を閉じる。

    LLM API 待ちで古い DB 接続が切れるのを防ぐために使用する。
    呼び出し元から `connections.close_all` を渡すことで、既存テストの
    `@patch("...connections.close_all")` 契約を壊さずに共有できる。

    Returns:
        接続を閉じた場合は True、atomic 内でスキップした場合は False。
    """
    if any(connection.in_atomic_block for connection in connections_handler.all()):
        return False
    close_fn = close_connections if close_connections is not None else connections_handler.close_all
    close_fn()
    return True


@overload
def build_openai_compatible_client(
    *,
    api_key: str,
    base_url: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
    **client_kwargs: Any,
) -> OpenAI: ...


@overload
def build_openai_compatible_client(
    *,
    api_key: str,
    base_url: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
    client_cls: Callable[..., TClient],
    **client_kwargs: Any,
) -> TClient: ...


def build_openai_compatible_client(
    *,
    api_key: str,
    base_url: str | None = None,
    extra_headers: Mapping[str, str] | None = None,
    client_cls: Callable[..., Any] = OpenAI,
    **client_kwargs: Any,
) -> Any:
    """OpenAI 互換 API クライアントを構築する。

    呼び出し元モジュールの `OpenAI` を `client_cls=OpenAI` として注入することで、
    既存の `@patch("<caller_module>.OpenAI")` テスト契約を維持したまま構築ロジックを統一する。
    """
    kwargs: dict[str, Any] = {"api_key": api_key, **client_kwargs}
    if base_url:
        kwargs["base_url"] = base_url
    if extra_headers:
        kwargs["default_headers"] = dict(extra_headers)
    return client_cls(**kwargs)
