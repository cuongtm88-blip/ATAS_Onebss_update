"""Google Sheets v4 writes and verification for ATS OneBSS."""
from __future__ import annotations

import asyncio
from functools import cached_property
import json
import math
import os
import re
import tempfile
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

SCOPE = "https://www.googleapis.com/auth/spreadsheets"
TOKEN_URI = "https://oauth2.googleapis.com/token"
SHEETS_EPOCH = datetime(1899, 12, 30)


def spreadsheet_id(url: str) -> str:
    parts = urlsplit(url)
    match = re.match(r"/spreadsheets/d/([A-Za-z0-9_-]+)(?:/|$)", parts.path)
    if parts.netloc != "docs.google.com" or parts.scheme != "https" or not match:
        raise ValueError("Hãy nhập đường dẫn Google Sheets dạng https://docs.google.com/spreadsheets/d/…")
    return match[1]


def ticket_timestamp(value: str) -> float:
    return (datetime.strptime(value, "%d/%m/%Y %H:%M") - SHEETS_EPOCH).total_seconds() / 86400


def authorize_desktop(client_file: Path, token_file: Path) -> None:
    """Perform one interactive OAuth consent and save the token atomically."""
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(client_file), [SCOPE])
    credentials = flow.run_local_server(
        host="127.0.0.1", port=0, authorization_prompt_message="",
        success_message="ATS OneBSS đã nhận quyền truy cập Google Sheets.",
        timeout_seconds=180, access_type="offline", prompt="consent",
    )
    if not credentials.refresh_token:
        raise RuntimeError("Google không cấp quyền truy cập ngoại tuyến cho ATS OneBSS.")
    token_file.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", encoding="utf-8", dir=token_file.parent, delete=False,
    ) as handle:
        temporary = Path(handle.name)
        try:
            handle.write(credentials.to_json())
            handle.flush()
            os.replace(temporary, token_file)
            # OAuth refresh tokens are long-lived credentials. Restrict access
            # to the current macOS user even when the parent directory is shared.
            os.chmod(token_file, 0o600)
        finally:
            temporary.unlink(missing_ok=True)


def _load_credentials(path: Path):
    from google.oauth2 import credentials, service_account

    with path.open(encoding="utf-8") as handle:
        info = json.load(handle)
    if info.get("type") == "service_account":
        if info.get("token_uri") != TOKEN_URI:
            raise ValueError("Địa chỉ cấp token của Service Account không hợp lệ.")
        identity = service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])
    else:
        identity = credentials.Credentials.from_authorized_user_info(info, scopes=[SCOPE])
    return identity


class SheetsApiError(RuntimeError):
    pass


class SheetsApi:
    def __init__(self, sheet_url: str, credentials_file: Path, timeout_ms: int):
        match = re.search(r"/spreadsheets/d/([A-Za-z0-9_-]+)(?:/|$)", sheet_url)
        if not match:
            raise ValueError("Không tìm thấy spreadsheet ID trong cấu hình Google Sheet.")
        self.url = f"https://sheets.googleapis.com/v4/spreadsheets/{match[1]}"
        self.credentials_file = credentials_file
        self.timeout = timeout_ms / 1000

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        return await asyncio.to_thread(self._request_sync, method, path, **kwargs)

    @cached_property
    def credentials(self):
        return _load_credentials(self.credentials_file)

    def _request_sync(self, method: str, path: str, **kwargs) -> dict:
        from google.auth.exceptions import GoogleAuthError
        from google.auth.transport.requests import AuthorizedSession
        from requests.exceptions import RequestException, Timeout

        url = f"{self.url}/{path}" if path and not path.startswith(":") else self.url + path
        try:
            with AuthorizedSession(self.credentials, max_refresh_attempts=0) as session:
                response = session.request(
                    method, url, timeout=self.timeout, **kwargs,
                )
        except RequestException as exc:
            reason = "hết thời gian chờ" if isinstance(exc, Timeout) else "lỗi kết nối"
            raise SheetsApiError(f"Google Sheets API {reason}. Kết quả ghi có thể chưa xác định.") from None

        except (OSError, ValueError, GoogleAuthError):
            raise SheetsApiError("Không xác thực được Google Sheets API. Kiểm tra cấu hình OAuth hoặc Service Account.") from None

        status = response.status_code
        if status >= 400:
            if status in (401, 403):
                reason = "kiểm tra quyền chỉnh sửa và trạng thái bật Sheets API"
            elif status == 429 or status >= 500:
                reason = "kiểm tra dữ liệu đã ghi trước khi thử lại ở chu kỳ sau"
            else:
                reason = "kiểm tra tên tab, vùng dữ liệu và số hàng có sẵn"
            raise SheetsApiError(f"Google Sheets API HTTP {status}, {reason}.")
        try:
            return response.json()
        except ValueError:
            raise SheetsApiError("Google Sheets API trả về phản hồi không hợp lệ.") from None

    async def workbook_title(self) -> str:
        result = await self._request("GET", "", params={"fields": "spreadsheetId,properties(title)"})
        title = result.get("properties", {}).get("title")
        if result.get("spreadsheetId") != self.url.rsplit("/", 1)[-1] or not isinstance(title, str) or not title.strip():
            raise SheetsApiError("Google Sheets API chưa xác nhận đúng workbook đích.")
        return title

    async def sheet_properties(self) -> list[dict]:
        result = await self._request(
            "GET", "", params={"fields": "sheets(properties(sheetId,title,index,hidden))"},
        )
        return [sheet["properties"] for sheet in result.get("sheets", [])]

    @staticmethod
    def _a1(sheet: str, cells: str) -> str:
        escaped = sheet.replace("'", "''")
        return f"'{escaped}'!{cells}"

    @staticmethod
    def _range(sheet: str, cells: str) -> str:
        return "values/" + quote(SheetsApi._a1(sheet, cells), safe="")

    async def batch_rows(self, sheets: list[str], cells: str) -> list[list[list]]:
        rows = []
        # Bound response size and query length on workbooks with many months.
        for start in range(0, len(sheets), 12):
            ranges = [self._a1(sheet, cells) for sheet in sheets[start:start + 12]]
            result = await self._request(
                "GET", "values:batchGet",
                params={"ranges": ranges, "valueRenderOption": "FORMATTED_VALUE"},
            )
            blocks = result.get("valueRanges", [])
            if len(blocks) != len(ranges):
                raise SheetsApiError("Google Sheets API chưa trả đủ vùng lịch sử giao phiếu.")
            rows.extend(block.get("values", []) for block in blocks)
        return rows

    async def rows(
        self, sheet: str, cells: str, render: str = "FORMATTED_VALUE", *,
        date_time_render: str | None = None,
    ) -> list[list]:
        params = {"valueRenderOption": render}
        if date_time_render is not None:
            params["dateTimeRenderOption"] = date_time_render
        result = await self._request("GET", self._range(sheet, cells), params=params)
        return result.get("values", [])

    async def update(self, sheet: str, cells: str, rows: list[list]) -> None:
        result = await self._request(
            "PUT", self._range(sheet, cells),
            params={"valueInputOption": "RAW"},
            json={"majorDimension": "ROWS", "values": rows},
        )
        if result.get("updatedRows") != len(rows):
            raise SheetsApiError(f"Google Sheets API chưa xác nhận đủ {len(rows)} dòng tại {sheet!r} ({cells}).")

    async def write_empty_rows(
        self, sheet: str, first: int, last_column: str, rows: list[list],
        *, first_column: str = "A", format_timestamp: bool = False,
    ) -> None:
        cells = f"{first_column}{first}:{last_column}{first + len(rows) - 1}"
        if any(value != "" for row in await self.rows(sheet, cells, "FORMULA") for value in row):
            raise SheetsApiError(f"Google Sheets API phát hiện dữ liệu trong vùng đích {sheet!r} ({cells}).")

        if format_timestamp:
            # Write each row and its date format together in one atomic Sheets request.
            metadata = await self._request(
                "GET", "", params={"fields": "sheets(properties(sheetId,title))"},
            )
            sheet_id = next(
                (item["properties"]["sheetId"] for item in metadata.get("sheets", [])
                 if item["properties"]["title"] == sheet),
                None,
            )
            if sheet_id is None:
                raise SheetsApiError(f"Google Sheets API không tìm thấy tab {sheet!r}.")
            await self._request("POST", ":batchUpdate", json={"requests": [
                {"updateCells": {
                    "start": {"sheetId": sheet_id, "rowIndex": first - 1, "columnIndex": 0},
                    "rows": [{"values": [
                        {"userEnteredValue": {"numberValue": row[0]}},
                        *[{"userEnteredValue": {"stringValue": value}} for value in row[1:]],
                    ]} for row in rows],
                    "fields": "userEnteredValue",
                }},
                {"repeatCell": {
                    "range": {
                        "sheetId": sheet_id,
                        "startRowIndex": first - 1, "endRowIndex": first - 1 + len(rows),
                        "startColumnIndex": 0, "endColumnIndex": 1,
                    },
                    "cell": {"userEnteredFormat": {"numberFormat": {
                        "type": "DATE_TIME", "pattern": "dd/MM/yyyy HH:mm",
                    }}},
                    "fields": "userEnteredFormat.numberFormat",
                }},
            ]})
        else:
            await self.update(sheet, cells, rows)

        confirmed = await self.rows(sheet, cells, "UNFORMATTED_VALUE")
        if len(confirmed) != len(rows) or any(
            not _same_value(expected, actual[index] if index < len(actual) else "")
            for expected_row, actual in zip(rows, confirmed)
            for index, expected in enumerate(expected_row)
        ):
            raise SheetsApiError(f"Google Sheets API chưa xác nhận dữ liệu tại {sheet!r} ({cells}).")
        print(f"Google Sheets API đã xác nhận ghi {len(rows)} dòng tại {sheet!r} ({cells}).")


def _same_value(expected, actual) -> bool:
    if isinstance(expected, float) and isinstance(actual, (int, float)):
        return math.isclose(expected, actual, rel_tol=0, abs_tol=1e-9)
    return expected == actual
