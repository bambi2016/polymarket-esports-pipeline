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
POLY_1271_SIGNATURE_TYPE = 3
HEX_CHARS = set("0123456789abcdefABCDEF")


def missing_base_config() -> List[str]:
    """Return config names needed before a CLOB client can be created."""
    required = {
        "POLYMARKET_PRIVATE_KEY": POLYMARKET_PRIVATE_KEY,
        "POLYMARKET_WALLET_ADDRESS": POLYMARKET_WALLET_ADDRESS,
    }
    return [name for name, value in required.items() if not str(value or "").strip()]


def _signature_type() -> int | None:
    if POLYMARKET_SIGNATURE_TYPE < 0:
        return None
    if POLYMARKET_SIGNATURE_TYPE not in (0, 1, 2, POLY_1271_SIGNATURE_TYPE):
        raise ValueError(
            "POLYMARKET_SIGNATURE_TYPE 当前只能配置为 -1/0/1/2/3；"
            f"当前值为 {POLYMARKET_SIGNATURE_TYPE}。"
        )
    return POLYMARKET_SIGNATURE_TYPE


def _ensure_ascii_config(name: str, value: str) -> None:
    try:
        value.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError(
            f"{name} 只能填写真实的 ASCII 十六进制值，不能包含中文占位符。"
            f"请检查启动命令里是否把“{name}=你的...”当成了值"
        )


def _validate_private_key(value: str) -> None:
    _ensure_ascii_config("POLYMARKET_PRIVATE_KEY", value)
    raw = value[2:] if value.startswith("0x") else value
    if value.startswith("POLYMARKET_PRIVATE_KEY="):
        raise ValueError("POLYMARKET_PRIVATE_KEY 只填写私钥本身，不要包含 POLYMARKET_PRIVATE_KEY= 前缀")
    if len(raw) != 64 or any(ch not in HEX_CHARS for ch in raw):
        raise ValueError("POLYMARKET_PRIVATE_KEY 格式不正确，应为 64 位十六进制私钥，可带 0x 前缀")


def _validate_wallet_address(value: str) -> None:
    _ensure_ascii_config("POLYMARKET_WALLET_ADDRESS", value)
    if value.startswith("POLYMARKET_WALLET_ADDRESS="):
        raise ValueError("POLYMARKET_WALLET_ADDRESS 只填写钱包地址本身，不要包含 POLYMARKET_WALLET_ADDRESS= 前缀")
    raw = value[2:] if value.startswith("0x") else value
    if not value.startswith("0x") or len(raw) != 40 or any(ch not in HEX_CHARS for ch in raw):
        raise ValueError("POLYMARKET_WALLET_ADDRESS 格式不正确，应为 0x 开头的 40 位十六进制地址")


def _validate_base_config() -> None:
    _validate_private_key(POLYMARKET_PRIVATE_KEY.strip())
    _validate_wallet_address(POLYMARKET_WALLET_ADDRESS.strip())


def clob_host() -> str:
    return str(config["apis"]["py"]["clob_base_url"]).rstrip("/")


@lru_cache(maxsize=1)
def _configure_sdk_http_timeout() -> None:
    """Patch py_clob_client's shared HTTP client so network calls cannot hang."""
    from py_clob_client.http_helpers import helpers

    helpers._http_client = httpx.Client(http2=True, timeout=CLOB_HTTP_TIMEOUT)


@lru_cache(maxsize=1)
def _configure_order_signature_type_compat() -> None:
    """Allow POLY_1271 signatureType=3 in the installed py_order_utils version."""
    from py_order_utils.builders.order_builder import OrderBuilder
    from py_order_utils.model.sides import BUY, SELL
    from py_order_utils.model.signatures import EOA, POLY_GNOSIS_SAFE, POLY_PROXY

    allowed_signature_types = {EOA, POLY_PROXY, POLY_GNOSIS_SAFE, POLY_1271_SIGNATURE_TYPE}

    def _is_non_negative_int_text(value: object) -> bool:
        text = str(value)
        return text.isnumeric() and int(text) >= 0

    def _validate_inputs(self, data) -> bool:
        return not (
            data.maker is None
            or data.tokenId is None
            or data.makerAmount is None
            or data.takerAmount is None
            or data.side is None
            or data.side not in [BUY, SELL]
            or not _is_non_negative_int_text(data.feeRateBps)
            or not _is_non_negative_int_text(data.nonce)
            or not _is_non_negative_int_text(data.expiration)
            or data.signatureType is None
            or int(data.signatureType) not in allowed_signature_types
        )

    OrderBuilder._validate_inputs = _validate_inputs


@lru_cache(maxsize=1)
def get_level_2_clob_client() -> Any:
    """Build a Level 2 authenticated CLOB client.

    API credentials are derived from the configured private key and kept in
    this process memory cache. They are not stored in config, database, or files.
    """
    missing = missing_base_config()
    if missing:
        raise ValueError("CLOB 鉴权需要配置：" + "、".join(missing))
    _validate_base_config()

    _configure_sdk_http_timeout()
    _configure_order_signature_type_compat()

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
