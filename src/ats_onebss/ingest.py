from __future__ import annotations

import asyncio
import json
import os
import ssl
import sys
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


INGEST_API_URL = "https://one-dieuhanh.fly.dev/api/ingest/tickets"
INGEST_API_TOKEN_ENV = "ATS_ONEBSS_INGEST_API_TOKEN"


class IngestApiError(RuntimeError):
    """A safe, user-presentable error from the ticket ingestion API."""


def _verified_urlopen(request: Request, timeout: int):
    """Use macOS system trust roots and keep API TLS verification enabled."""
    if sys.platform == "darwin":
        import truststore

        context = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        return urlopen(request, timeout=timeout, context=context)
    return urlopen(request, timeout=timeout)


class IngestApiClient:
    def __init__(self, token: str = "", endpoint: str = INGEST_API_URL):
        self.token = token.strip()
        self.endpoint = endpoint

    @property
    def enabled(self) -> bool:
        return bool(self.token)

    @classmethod
    def from_environment(cls) -> "IngestApiClient":
        return cls(os.environ.get(INGEST_API_TOKEN_ENV, ""))

    async def push_pending(self, records: list[dict[str, str]]) -> dict[str, Any]:
        if not self.enabled or not records:
            return {"invalid": []}
        tickets = []
        for row in records:
            ticket = {
                "Ngày giao": row.get("sheet_timestamp", ""),
                "Mã giao dịch": row.get("transaction_id", ""),
                "Mã thuê bao": row.get("subscriber_id", ""),
                "Dịch vụ": row.get("service", ""),
                "Người thực hiện": row.get("assignee", ""),
                "Tỉnh": row.get("labor_province", ""),
                "Tên dự án": row.get("project_name", ""),
                "Tên thuê bao": row.get("subscriber_name", ""),
                "Loại HĐ": row.get("contract_type", ""),
                "Địa chỉ lắp đặt": row.get("labor_address", ""),
            }
            previous_assignee = row.get("api_previous_assignee", "")
            if str(row.get("api_reassignment", "0")) == "1":
                ticket["Loại cập nhật"] = "Giao lại"
                ticket["Người thực hiện trước"] = previous_assignee
            tickets.append(ticket)
        return await asyncio.to_thread(self._post, tickets)

    def _post(self, tickets: list[dict[str, str]]) -> dict[str, Any]:
        body = json.dumps({"tickets": tickets}, ensure_ascii=False).encode("utf-8")
        request = Request(
            self.endpoint,
            data=body,
            headers={
                "X-Ingest-Token": self.token,
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
            },
            method="POST",
        )
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                with _verified_urlopen(request, timeout=25) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                if not isinstance(payload, dict) or not payload.get("ok"):
                    raise IngestApiError("API không xác nhận đã nhận phiếu.")
                return payload
            except HTTPError as error:
                try:
                    data = json.loads(error.read().decode("utf-8", errors="replace"))
                    detail = str(data.get("error") or data.get("message") or "")
                except (ValueError, AttributeError):
                    detail = ""
                message = f"API phiếu trả HTTP {error.code}"
                if detail:
                    if self.token:
                        detail = detail.replace(self.token, "[đã ẩn token]")
                    message += f" ({detail[:160]})"
                if error.code < 500:
                    raise IngestApiError(message) from None
                last_error = IngestApiError(message)
            except (URLError, TimeoutError, OSError, ValueError) as error:
                detail = getattr(error, "reason", error)
                detail_text = str(detail).strip()
                last_error = IngestApiError(
                    f"Không kết nối/đọc được API phiếu: {type(error).__name__}"
                    + (f" ({detail_text[:240]})" if detail_text else "")
                )
            if attempt < 2:
                time.sleep(2)
        assert last_error is not None
        raise last_error
