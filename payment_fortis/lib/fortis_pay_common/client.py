import logging
import threading
import time
from typing import Optional
from urllib.parse import urljoin, urlsplit

import requests

_logger = logging.getLogger(__name__)

# Connect and read timeouts, in seconds. The total stays well below the
# default `limit_time_real` of an Odoo worker.
TIMEOUT = (5, 25)

_local = threading.local()


def get_session() -> requests.Session:
    """Return the HTTP session of the current thread (keep-alive connections)."""
    session = getattr(_local, "session", None)
    if session is None:
        session = _local.session = requests.Session()
    return session


def redacted_request_line(method, url):
    """Method and path only. The query string can hold e-mail filters."""
    return f"{method} {urlsplit(url).path}"


def redacted_response_line(status_code, decoded):
    """Status code and Fortis resource ID only; payloads hold personal data and tokens."""
    resource_id = None
    if isinstance(decoded, dict):
        data = decoded.get("data")
        if isinstance(data, dict):
            resource_id = data.get("id")
    return f"HTTP {status_code} id={resource_id or '-'}"


class FortisError(Exception):

    def __init__(self, message, errors=None, status_code=None):
        super().__init__(message)
        self.message = message
        self.errors = errors
        self.status_code = status_code


class ApiResponse:

    def __init__(
        self,
        success: bool,
        status_code: int,
        data: Optional[dict] = None,
        message: Optional[str] = None,
        errors: Optional[dict] = None,
    ):
        self.success = success
        self.status_code = status_code
        self.data = data
        self.message = message
        self.errors = errors

    @classmethod
    def success_response(cls, status_code: int, data: Optional[dict] = None):
        return cls(success=True, status_code=status_code, data=data)

    @classmethod
    def error_response(
        cls, status_code: int, message: str, errors: Optional[dict] = None
    ):
        return cls(
            success=False, status_code=status_code, message=message, errors=errors
        )

    def to_dict(self) -> dict:
        return {
            "success": self.success,
            "status_code": self.status_code,
            "data": self.data,
            "message": self.message,
            "errors": self.errors,
        }


class RetryHandler:
    """Retry transient failures of GET requests with exponential backoff.

    POST, PUT, PATCH and DELETE are never retried: Fortis may already have
    processed a request that timed out, and a retry could charge or refund twice.
    """

    RETRYABLE_METHODS = ("GET",)

    def __init__(
        self,
        max_attempts=3,
        base_delay_ms=200,
        multiplier=2.0,
        retryable_status_codes=(0, 408, 429, 500, 502, 503, 504),
    ):
        self.max_attempts = max(1, int(max_attempts))
        self.base_delay_ms = max(0, int(base_delay_ms))
        self.multiplier = max(1.0, float(multiplier))
        self.retryable_status_codes = tuple(retryable_status_codes)

    def execute(self, method, operation, logger=None):
        attempts = self.max_attempts if method in self.RETRYABLE_METHODS else 1
        result = None
        for attempt in range(1, attempts + 1):
            result = operation()
            if (
                result.success
                or result.status_code not in self.retryable_status_codes
                or attempt >= attempts
            ):
                return result
            self._sleep_before_retry(attempt, attempts, logger, result.status_code)
        return result

    def _sleep_before_retry(self, attempt, attempts, logger, status_code):
        delay_ms = int(self.base_delay_ms * (self.multiplier ** (attempt - 1)))
        if logger:
            logger.warning(
                "Retryable Fortis API failure, attempt %s/%s: HTTP %s",
                attempt, attempts, status_code,
            )
        if delay_ms:
            time.sleep(delay_ms / 1000.0)


class FortisHttpClient:
    """The single client used for every Fortis v1 call."""

    def __init__(self, config, logger=None, retry_handler=None):
        self.config = config
        self.logger = logger or _logger
        self.retry_handler = retry_handler

    def build_headers(self) -> dict:
        return {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "user-id": self.config.get_user_id() or "",
            "user-api-key": self.config.get_user_api_key() or "",
            "developer-id": self.config.get_developer_id() or "",
        }

    def resolve_url(self, endpoint: str) -> str:
        return urljoin(self.config.get_api_url(), endpoint)

    def request(
        self, method: str, endpoint: str, data: Optional[dict] = None
    ) -> ApiResponse:
        url = self.resolve_url(endpoint)
        if self.retry_handler:
            return self.retry_handler.execute(
                method,
                lambda: self._request_once(method, url, data),
                logger=self.logger,
            )
        return self._request_once(method, url, data)

    def get(self, endpoint: str, data: Optional[dict] = None) -> ApiResponse:
        return self.request("GET", endpoint, data)

    def post(self, endpoint: str, data: Optional[dict] = None) -> ApiResponse:
        return self.request("POST", endpoint, data)

    def patch(self, endpoint: str, data: Optional[dict] = None) -> ApiResponse:
        return self.request("PATCH", endpoint, data)

    def put(self, endpoint: str, data: Optional[dict] = None) -> ApiResponse:
        return self.request("PUT", endpoint, data)

    def delete(self, endpoint: str, data: Optional[dict] = None) -> ApiResponse:
        return self.request("DELETE", endpoint, data)

    def make_request(self, endpoint, method="POST", payload=None, log_error=True):
        """Send the request and return the decoded body.

        :raise FortisError: When the call failed or Fortis returned an error.
        """
        response = self.request(method, endpoint, payload)
        if not response.success:
            if log_error:
                self.logger.warning(
                    "Fortis request %s failed: HTTP %s",
                    redacted_request_line(method, self.resolve_url(endpoint)),
                    response.status_code,
                )
            raise FortisError(
                response.message or "Fortis request failed",
                errors=response.errors,
                status_code=response.status_code,
            )
        return response.data if response.data is not None else {}

    def _logging_enabled(self):
        return bool(self.config.get("enable_logging", False))

    def _request_once(
        self, method: str, url: str, data: Optional[dict] = None
    ) -> ApiResponse:
        if self._logging_enabled():
            self.logger.debug("Fortis Request: %s", redacted_request_line(method, url))
        try:
            if method == "GET":
                response = get_session().get(
                    url, params=data or None, headers=self.build_headers(), timeout=TIMEOUT
                )
            else:
                response = get_session().request(
                    method, url, json=data or {}, headers=self.build_headers(), timeout=TIMEOUT
                )
        except requests.exceptions.RequestException as e:
            self.logger.warning(
                "Fortis request %s failed: %s",
                redacted_request_line(method, url),
                type(e).__name__,
            )
            return ApiResponse.error_response(0, "Could not reach Fortis")

        status_code = response.status_code
        try:
            decoded = response.json()
        except ValueError:
            decoded = None
        if self._logging_enabled():
            self.logger.debug(
                "Fortis Response: %s", redacted_response_line(status_code, decoded)
            )

        if 200 <= status_code < 300:
            if isinstance(decoded, dict) and decoded.get("type") == "Error":
                return ApiResponse.error_response(
                    status_code,
                    decoded.get("detail") or decoded.get("title") or "API error",
                    errors=(decoded.get("meta") or {}).get("errors"),
                )
            return ApiResponse.success_response(status_code, decoded)

        message = "HTTP error"
        errors = None
        if isinstance(decoded, dict):
            message = (
                decoded.get("detail")
                or decoded.get("title")
                or decoded.get("message")
                or message
            )
            meta = decoded.get("meta") or {}
            errors = meta.get("details") or meta.get("errors") or decoded.get("errors")
        return ApiResponse.error_response(status_code, message, errors=errors)
