"""Lava Top API client.

Docs: https://gate.lava.top/docs

Flow:
1. create_invoice() → returns {id, status, amountTotal, paymentUrl}
2. user opens paymentUrl, pays on Lava
3. check_invoice(invoice_id) polls status
4. if status in {"completed", "subscription-active"} → activate subscription
"""
from __future__ import annotations

import logging
import os
from typing import Any, Optional

import aiohttp

log = logging.getLogger(__name__)

LAVA_BASE_URL = "https://gate.lava.top"

PAID_STATUSES = {"completed", "subscription-active"}
FAILED_STATUSES = {"failed", "cancelled", "subscription-expired", "subscription-cancelled", "subscription-failed"}

# Lava periodicity → days for subscription extension.
PERIODICITY_DAYS = {
    "MONTHLY": 30,
    "PERIOD_90_DAYS": 90,
    "PERIOD_180_DAYS": 180,
    "PERIOD_YEAR": 365,
    "ONE_TIME": 30,  # treat one-time as monthly
}

# Allowed periodicity values for create_invoice.
VALID_PERIODICITIES = set(PERIODICITY_DAYS.keys())


def days_for_periodicity(periodicity: str) -> int:
    return PERIODICITY_DAYS.get(periodicity.upper(), 30)


def _api_key() -> str:
    return os.getenv("LAVA_API_KEY", "")


def _default_offer_id() -> str:
    return os.getenv("LAVA_OFFER_ID", "")


# Backward-compat module attributes (read each access)
def __getattr__(name: str) -> Any:  # pragma: no cover
    if name == "LAVA_API_KEY":
        return _api_key()
    if name == "LAVA_OFFER_ID":
        return _default_offer_id()
    raise AttributeError(name)


def is_configured() -> bool:
    return bool(_api_key()) and bool(_default_offer_id())


def _headers() -> dict[str, str]:
    return {
        "X-Api-Key": _api_key(),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }


def synthetic_email(user_id: int) -> str:
    """Lava требует email. Используем синтетический по telegram user_id."""
    return f"u{user_id}@cozymind.bot"


async def create_invoice(
    user_id: int,
    offer_id: Optional[str] = None,
    currency: str = "RUB",
    periodicity: str = "MONTHLY",
    buyer_language: str = "RU",
    payment_method: Optional[str] = None,
) -> dict[str, Any]:
    """Create payment invoice.

    Returns dict with keys: id, status, amountTotal {currency, amount}, paymentUrl.
    Raises RuntimeError on API error.
    """
    if not _api_key():
        raise RuntimeError("LAVA_API_KEY не задан в .env")

    target_offer = offer_id or _default_offer_id()
    if not target_offer:
        raise RuntimeError("LAVA_OFFER_ID не задан в .env")

    url = f"{LAVA_BASE_URL}/api/v2/invoice"
    body: dict[str, Any] = {
        "email": synthetic_email(user_id),
        "offerId": target_offer,
        "currency": currency,
        "periodicity": periodicity,
        "buyerLanguage": buyer_language,
    }
    if payment_method:
        body["paymentMethod"] = payment_method

    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(url, json=body, headers=_headers()) as resp:
            text = await resp.text()
            try:
                data = await resp.json(content_type=None)
            except Exception:
                data = {"raw": text}
            if resp.status >= 400:
                log.error("Lava create_invoice error %s: %s", resp.status, text)
                raise RuntimeError(f"Lava API {resp.status}: {data}")
            log.info("Lava invoice created: id=%s status=%s", data.get("id"), data.get("status"))
            return data


async def check_invoice(invoice_id: str) -> dict[str, Any]:
    """Get current status of invoice. Returns invoice object or raises."""
    if not _api_key():
        raise RuntimeError("LAVA_API_KEY не задан в .env")

    url = f"{LAVA_BASE_URL}/api/v1/invoices/{invoice_id}"
    headers = {"X-Api-Key": _api_key(), "Accept": "application/json"}

    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url, headers=headers) as resp:
            text = await resp.text()
            try:
                data = await resp.json(content_type=None)
            except Exception:
                data = {"raw": text}
            if resp.status == 404:
                # Some Lava deployments use /api/v2/invoices — fallback
                fallback_url = f"{LAVA_BASE_URL}/api/v2/invoices/{invoice_id}"
                async with session.get(fallback_url, headers=headers) as resp2:
                    text2 = await resp2.text()
                    try:
                        data2 = await resp2.json(content_type=None)
                    except Exception:
                        data2 = {"raw": text2}
                    if resp2.status >= 400:
                        log.error("Lava check_invoice fallback error %s: %s", resp2.status, text2)
                        raise RuntimeError(f"Lava API {resp2.status}: {data2}")
                    return data2
            if resp.status >= 400:
                log.error("Lava check_invoice error %s: %s", resp.status, text)
                raise RuntimeError(f"Lava API {resp.status}: {data}")
            return data


def _normalize_status(status: str) -> str:
    """Lava API mixes uppercase/lowercase and _ vs - between endpoints. Normalize."""
    return status.lower().replace("_", "-") if status else ""


def is_paid(status: str) -> bool:
    return _normalize_status(status) in PAID_STATUSES


def is_failed(status: str) -> bool:
    return _normalize_status(status) in FAILED_STATUSES
