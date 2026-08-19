"""Shared Polymarket CLOB authentication helpers."""

from __future__ import annotations

from functools import lru_cache
from typing import Any, List

import httpx

from src.utils.config import config
from webapp.settings import (
    POLYMARKET_CHAIN_ID,
    POLYMARKET_PRIVATE_KEY,
    POLYMARKET_SIGNATURE_TYPE,
    POLYMARKET_WALLET_ADDRESS,
)

CLOB_HTTP_TIMEOUT = httpx.Timeout(8.0, connect=4.0)


def missing_base_config() -> List[str]:
    """Return config names needed before a CLOB client can be created."""
    required = {
        "POLYMARKET_PRIVATE_KEY": POLYMARKET_PRIVATE_KEY,
        "POLYMARKET_WALLET_ADDRESS": POLYMARKET_WALLET_ADDRESS,
    }
    return [name for name, value in required.items() if not str(value or "").strip()]


def _signature_type() -> int | None:
    return None if POLYMARKET_SIGNATURE_TYPE < 0 else POLYMARKET_SIGNATURE_TYPE


def clob_host() -> str:
    return str(config["apis"]["py"]["clob_base_url"]).rstrip("/")


@lru_cache(maxsize=1)
def _configure_sdk_http_timeout() -> None:
    """Patch py_clob_client's shared HTTP client so network calls cannot hang."""
    from py_clob_client.http_helpers import helpers

    helpers._http_client = httpx.Client(http2=True, timeout=CLOB_HTTP_TIMEOUT)


@lru_cache(maxsize=1)
def get_level_2_clob_client() -> Any:
    """Build a Level 2 authenticated CLOB client.

    API credentials are derived from the configured private key and kept in
    this process memory cache. They are not stored in config, database, or files.
    """
    missing = missing_base_config()
    if missing:
        raise ValueError("CLOB 鉴权需要配置：" + "、".join(missing))

    _configure_sdk_http_timeout()

    from py_clob_client.client import ClobClient

    client = ClobClient(
        clob_host(),
        chain_id=POLYMARKET_CHAIN_ID,
        key=POLYMARKET_PRIVATE_KEY,
        signature_type=_signature_type(),
        funder=POLYMARKET_WALLET_ADDRESS,
    )

    client.set_api_creds(client.create_or_derive_api_creds())
    return client
