"""Cloud archive provider contract, bounded I/O helpers, and S3 adapter."""

from __future__ import annotations

import hashlib
import inspect
import ipaddress
import os
import queue
import threading
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, ClassVar, Protocol
from urllib.parse import SplitResult, urlsplit, urlunsplit

from .errors import ArchiveUnavailableError, IntegrityError, PayloadLimitError
from .types import content_hash, utc_now


class ArchiveProvider(Protocol):
    name: str

    def put(self, object_key: str, payload: bytes) -> str: ...

    def get(self, object_key: str, *, max_bytes: int | None = None) -> bytes: ...

    def exists(self, object_key: str) -> bool: ...


class S3ArchiveProvider:
    """S3-compatible archive provider using an injected client.

    The client is intentionally injected so credentials remain outside Noyra's
    subject database and the optional cloud dependency is not needed by the
    desktop build.
    """

    name = "s3"
    _global_sdk_call_gate: ClassVar[threading.BoundedSemaphore] = threading.BoundedSemaphore(4)
    _global_body_close_gate: ClassVar[threading.BoundedSemaphore] = threading.BoundedSemaphore(4)

    def __init__(
        self,
        client: Any,
        *,
        bucket: str,
        prefix: str = "",
        attempts: int = 3,
        backoff_seconds: float = 0.2,
        server_side_encryption: str = "AES256",
        kms_key_id: str | None = None,
        endpoint_url: str | None = None,
        region_name: str | None = None,
        account_id: str | None = None,
        operation_timeout_seconds: float = 30.0,
        readiness_ttl_seconds: float = 60.0,
        circuit_failure_threshold: int = 3,
        circuit_cooldown_seconds: float = 30.0,
    ):
        if type(client).__module__.startswith("botocore."):
            from .runtime_logging import install_cloud_history_safety

            install_cloud_history_safety()
        if not bucket.strip() or attempts < 1 or backoff_seconds < 0:
            raise ValueError("invalid S3 archive configuration")
        if not 0 < operation_timeout_seconds <= 600:
            raise ValueError("S3 archive operation timeout is invalid")
        if not 1 <= readiness_ttl_seconds <= 3_600:
            raise ValueError("S3 archive readiness TTL is invalid")
        if not 1 <= circuit_failure_threshold <= 20:
            raise ValueError("S3 archive circuit threshold is invalid")
        if not 1 <= circuit_cooldown_seconds <= 3_600:
            raise ValueError("S3 archive circuit cooldown is invalid")
        self.client = client
        self.bucket = bucket
        self.prefix = prefix.strip("/")
        self.attempts = attempts
        self.backoff_seconds = backoff_seconds
        if server_side_encryption not in {"AES256", "aws:kms"}:
            raise ValueError("S3 archive encryption must be AES256 or aws:kms")
        if server_side_encryption == "aws:kms" and not (kms_key_id and kms_key_id.strip()):
            raise ValueError("S3 KMS encryption requires a key ID")
        self.server_side_encryption = server_side_encryption
        self.kms_key_id = kms_key_id
        metadata = getattr(client, "meta", None)
        discovered_endpoint = endpoint_url or getattr(metadata, "endpoint_url", None)
        discovered_region = region_name or getattr(metadata, "region_name", None)
        discovered_account = (
            account_id
            or getattr(client, "account_id", None)
            or getattr(metadata, "account_id", None)
        )
        self.endpoint_url = self._canonical_endpoint(discovered_endpoint)
        self.region_name = str(discovered_region or "unknown").strip().lower()
        self.account_id = str(discovered_account or "unknown").strip()
        self.operation_timeout_seconds = operation_timeout_seconds
        self.readiness_ttl_seconds = readiness_ttl_seconds
        self.circuit_failure_threshold = circuit_failure_threshold
        self.circuit_cooldown_seconds = circuit_cooldown_seconds
        self._state_lock = threading.Lock()
        # A boto call that ignores its socket timeout is quarantined in this
        # single slot.  This prevents a slow/hung SDK from creating an
        # unbounded daemon-thread herd or allowing overlapping late writes.
        self._sdk_call_gate = threading.BoundedSemaphore(1)
        self._body_close_gate = threading.BoundedSemaphore(1)
        self._consecutive_failures = 0
        self._circuit_open_until = 0.0
        self._circuit_probe_required = False
        self._readiness_checked_at = 0.0
        self._readiness_status: dict[str, Any] | None = None
        self.provider_id = content_hash(
            {
                "provider": self.name,
                "endpoint_url": self.endpoint_url,
                "region_name": self.region_name,
                "account_id": self.account_id,
                "bucket": bucket,
                "prefix": self.prefix,
                "server_side_encryption": server_side_encryption,
                "kms_key_id": kms_key_id,
            }
        )

    def _owner_parameters(self) -> dict[str, Any]:
        """Bind S3 requests to the configured bucket owner when available.

        ``account_id`` is not merely part of the local provider hash: AWS S3
        validates ``ExpectedBucketOwner`` server-side and rejects credentials
        that resolve the same bucket name in a different account.  Compatible
        endpoints that do not implement this request contract fail readiness
        closed instead of silently weakening the identity binding.
        """
        if self.account_id == "unknown":
            return {}
        return {"ExpectedBucketOwner": self.account_id}

    def put(self, object_key: str, payload: bytes) -> str:
        key = self._key(object_key)
        digest = hashlib.sha256(payload).hexdigest()
        deadline = time.monotonic() + self.operation_timeout_seconds
        encryption_args: dict[str, Any] = {"ServerSideEncryption": self.server_side_encryption}
        if self.kms_key_id is not None:
            encryption_args["SSEKMSKeyId"] = self.kms_key_id
        # Archive payloads are already bounded in memory.  Using boto3's
        # upload_fileobj would create an internal s3transfer thread pool outside
        # Noyra's provider/global worker limits, so publish through one SDK call.
        self._call(
            self.client.put_object,
            deadline=deadline,
            Bucket=self.bucket,
            Key=key,
            Body=payload,
            Metadata={"sha256": digest},
            **self._owner_parameters(),
            **encryption_args,
        )
        return digest

    def get(self, object_key: str, *, max_bytes: int | None = None) -> bytes:
        if max_bytes is not None and max_bytes < 1:
            raise ValueError("archive read limit must be positive")
        deadline = time.monotonic() + self.operation_timeout_seconds
        try:
            response = self._call(
                self.client.get_object,
                deadline=deadline,
                Bucket=self.bucket,
                Key=self._key(object_key),
                **self._owner_parameters(),
            )
        except Exception as error:
            if self._is_missing_error(error):
                raise FileNotFoundError(f"archive object is missing: {object_key}") from error
            raise
        body = response["Body"]
        try:
            if hasattr(body, "read"):
                if max_bytes is None:
                    payload = bytes(self._invoke_until_deadline(body.read, deadline))
                else:
                    chunks = bytearray()
                    while len(chunks) <= max_bytes:
                        chunk = self._invoke_until_deadline(
                            body.read,
                            deadline,
                            min(1024 * 1024, max_bytes + 1 - len(chunks)),
                        )
                        if not chunk:
                            break
                        if len(chunk) > max_bytes + 1 - len(chunks):
                            raise PayloadLimitError(
                                "archive object exceeds the configured read limit"
                            )
                        chunks.extend(chunk)
                    payload = bytes(chunks)
            else:
                payload = bytes(body)
        finally:
            self._close_response_body(body, deadline)
        if max_bytes is not None and len(payload) > max_bytes:
            raise PayloadLimitError("archive object exceeds the configured read limit")
        expected = response.get("Metadata", {}).get("sha256")
        if expected is not None and expected != hashlib.sha256(payload).hexdigest():
            raise IntegrityError("S3 archive checksum mismatch")
        return payload

    def exists(self, object_key: str) -> bool:
        try:
            self._call(
                self.client.head_object,
                deadline=time.monotonic() + self.operation_timeout_seconds,
                Bucket=self.bucket,
                Key=self._key(object_key),
                **self._owner_parameters(),
            )
        except Exception:
            return False
        return True

    def readiness(self, *, force: bool = False) -> dict[str, Any]:
        """Return cached, verified provider readiness without treating construction as proof."""
        now = time.monotonic()
        with self._state_lock:
            if not force and self._circuit_probe_required and self._circuit_open_until > now:
                if self._readiness_status is not None:
                    return dict(self._readiness_status)
                return {
                    **self.identity(),
                    "ready": False,
                    "last_checked_at": utc_now(),
                    "error": "circuit_open",
                }
            probe_due = self._circuit_probe_required and self._circuit_open_until <= now
            if (
                not force
                and not probe_due
                and self._readiness_status is not None
                and now - self._readiness_checked_at < self.readiness_ttl_seconds
            ):
                return dict(self._readiness_status)
        try:
            self._call(
                self.client.head_bucket,
                deadline=now + self.operation_timeout_seconds,
                bypass_circuit=True,
                Bucket=self.bucket,
                **self._owner_parameters(),
            )
        except Exception as error:
            status: dict[str, Any] = {
                **self.identity(),
                "ready": False,
                "last_checked_at": utc_now(),
                "error": type(error).__name__,
            }
        else:
            status = {
                **self.identity(),
                "ready": True,
                "last_checked_at": utc_now(),
                "error": None,
            }
        self._set_readiness_status(status)
        return dict(status)

    def _set_readiness_status(self, status: dict[str, Any]) -> None:
        with self._state_lock:
            self._readiness_checked_at = time.monotonic()
            self._readiness_status = status

    def identity(self) -> dict[str, str]:
        return {
            "provider_id": self.provider_id,
            "endpoint_url": self.endpoint_url,
            "region_name": self.region_name,
            "account_id": self.account_id,
            "bucket": self.bucket,
            "prefix": self.prefix,
        }

    def _key(self, object_key: str) -> str:
        if not object_key.strip() or "\\" in object_key or object_key.startswith("/"):
            raise ValueError("archive object key must be a relative POSIX path")
        key = f"{self.prefix}/{object_key}" if self.prefix else object_key
        if ".." in Path(key).parts:
            raise ValueError("archive object key escapes provider prefix")
        return key

    def _call(
        self,
        function: Any,
        *,
        deadline: float | None = None,
        bypass_circuit: bool = False,
        **kwargs: Any,
    ) -> Any:
        end = deadline or (time.monotonic() + self.operation_timeout_seconds)
        if not bypass_circuit:
            self._require_closed_circuit()
        last: Exception | None = None
        for attempt in range(self.attempts):
            try:
                result = self._invoke_until_deadline(function, end, **kwargs)
            except Exception as error:
                last = error
                if isinstance(error, (TimeoutError, ArchiveUnavailableError)):
                    break
                if attempt + 1 < self.attempts:
                    delay = self.backoff_seconds * (2**attempt)
                    remaining = end - time.monotonic()
                    if remaining <= delay:
                        last = TimeoutError("S3 archive operation deadline exceeded")
                        break
                    time.sleep(delay)
            else:
                if bypass_circuit:
                    self._record_readiness_success()
                else:
                    self._record_provider_success()
                return result
        assert last is not None
        if not self._is_missing_error(last):
            self._record_provider_failure()
        raise last

    def _invoke_until_deadline(
        self,
        function: Any,
        deadline: float,
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("S3 archive operation deadline exceeded")
        if not self._global_sdk_call_gate.acquire(timeout=remaining):
            raise ArchiveUnavailableError("S3 archive process capacity is exhausted")
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not self._sdk_call_gate.acquire(timeout=max(0.0, remaining)):
            self._global_sdk_call_gate.release()
            raise ArchiveUnavailableError("S3 archive provider call is still in progress")
        outcome: queue.Queue[tuple[bool, Any]] = queue.Queue(maxsize=1)

        def invoke() -> None:
            try:
                outcome.put((True, function(*args, **kwargs)))
            except Exception as error:  # provider exceptions are returned to the caller
                outcome.put((False, error))
            finally:
                self._sdk_call_gate.release()
                self._global_sdk_call_gate.release()

        worker = threading.Thread(target=invoke, name="noyra-s3-call", daemon=True)
        try:
            worker.start()
        except BaseException:
            self._sdk_call_gate.release()
            self._global_sdk_call_gate.release()
            raise
        try:
            succeeded, value = outcome.get(timeout=remaining)
        except queue.Empty as error:
            raise TimeoutError("S3 archive operation deadline exceeded") from error
        if succeeded:
            return value
        raise value

    def _close_response_body(self, body: Any, deadline: float) -> None:
        """Close a GET body without allowing cleanup to violate the operation deadline.

        A timed-out ``read`` still owns the provider SDK slot.  Closing through
        that same slot can therefore never run, leaking the response and
        preventing the close from interrupting the blocked read.  Cleanup uses
        a separate, globally and per-provider bounded daemon slot.  The caller
        waits only for deadline headroom; after timeout, close continues in the
        bounded cleanup worker.
        """
        close = getattr(body, "close", None)
        if not callable(close):
            return
        if not self._global_body_close_gate.acquire(blocking=False):
            return
        if not self._body_close_gate.acquire(blocking=False):
            self._global_body_close_gate.release()
            return
        completed = threading.Event()

        def invoke_close() -> None:
            try:
                with suppress(Exception):
                    close()
            finally:
                completed.set()
                self._body_close_gate.release()
                self._global_body_close_gate.release()

        worker = threading.Thread(
            target=invoke_close,
            name="noyra-s3-body-close",
            daemon=True,
        )
        try:
            worker.start()
        except BaseException:
            self._body_close_gate.release()
            self._global_body_close_gate.release()
            return
        remaining = deadline - time.monotonic()
        if remaining > 0:
            completed.wait(timeout=remaining)

    def _require_closed_circuit(self) -> None:
        now = time.monotonic()
        with self._state_lock:
            if self._circuit_open_until > now:
                raise ArchiveUnavailableError("S3 archive provider circuit is open")
            if self._circuit_probe_required:
                raise ArchiveUnavailableError("S3 archive provider requires a readiness probe")

    def _record_provider_success(self) -> None:
        with self._state_lock:
            self._consecutive_failures = 0
            self._readiness_checked_at = time.monotonic()
            self._readiness_status = {
                **self.identity(),
                "ready": True,
                "last_checked_at": utc_now(),
                "error": None,
            }

    def _record_readiness_success(self) -> None:
        with self._state_lock:
            self._consecutive_failures = 0
            self._circuit_open_until = 0.0
            self._circuit_probe_required = False
            self._readiness_checked_at = time.monotonic()
            self._readiness_status = {
                **self.identity(),
                "ready": True,
                "last_checked_at": utc_now(),
                "error": None,
            }

    def _record_provider_failure(self) -> None:
        with self._state_lock:
            self._consecutive_failures += 1
            self._readiness_checked_at = time.monotonic()
            self._readiness_status = {
                **self.identity(),
                "ready": False,
                "last_checked_at": utc_now(),
                "error": "provider_failure",
            }
            if self._consecutive_failures >= self.circuit_failure_threshold:
                self._circuit_open_until = time.monotonic() + self.circuit_cooldown_seconds
                self._circuit_probe_required = True

    @staticmethod
    def _canonical_endpoint(endpoint: Any) -> str:
        if endpoint is None or not str(endpoint).strip():
            return "aws-default"
        parsed = urlsplit(str(endpoint).strip())
        if parsed.scheme not in {"http", "https"} or parsed.hostname is None:
            raise ValueError("S3 endpoint URL is invalid")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("S3 endpoint URL cannot contain credentials, query, or fragment")
        raw_host = parsed.hostname
        try:
            host = str(ipaddress.ip_address(raw_host)).lower()
        except ValueError:
            try:
                host = raw_host.encode("idna").decode("ascii").lower()
            except UnicodeError as error:
                raise ValueError("S3 endpoint hostname is invalid") from error
        try:
            port = parsed.port
        except ValueError as error:
            raise ValueError("S3 endpoint URL port is invalid") from error
        default_port = 443 if parsed.scheme == "https" else 80
        netloc = f"[{host}]" if ":" in host else host
        if port is not None and port != default_port:
            netloc = f"{netloc}:{port}"
        return urlunsplit(
            SplitResult(
                parsed.scheme.lower(),
                netloc,
                parsed.path.rstrip("/"),
                "",
                "",
            )
        )

    @staticmethod
    def _is_missing_error(error: Exception) -> bool:
        if isinstance(error, KeyError):
            return True
        response = getattr(error, "response", None)
        if not isinstance(response, dict):
            return False
        error_detail = response.get("Error")
        if not isinstance(error_detail, dict):
            return False
        return str(error_detail.get("Code", "")) in {"404", "NoSuchKey", "NotFound"}

    @classmethod
    def from_env(cls) -> S3ArchiveProvider:
        from .runtime_logging import install_cloud_history_safety

        bucket = os.getenv("NOYRA_ARCHIVE_S3_BUCKET", "").strip()
        if not bucket:
            raise ValueError("NOYRA_ARCHIVE_S3_BUCKET is required")
        try:
            from importlib import import_module

            boto3 = import_module("boto3")
            install_cloud_history_safety()
        except ImportError as error:
            raise RuntimeError("install Noyra's optional cloud dependency") from error
        endpoint = os.getenv("NOYRA_ARCHIVE_S3_ENDPOINT") or None
        region = os.getenv("NOYRA_ARCHIVE_S3_REGION") or None
        account_id = os.getenv("NOYRA_ARCHIVE_S3_ACCOUNT_ID", "").strip()
        if not account_id:
            raise ValueError("NOYRA_ARCHIVE_S3_ACCOUNT_ID is required for stable provider identity")
        if endpoint is not None and urlsplit(endpoint).scheme.lower() != "https":
            raise ValueError("NOYRA_ARCHIVE_S3_ENDPOINT must use HTTPS")
        try:
            Config = import_module("botocore.config").Config
        except ImportError as error:
            raise RuntimeError("install Noyra's optional cloud dependency") from error
        connect_timeout = float(os.getenv("NOYRA_ARCHIVE_S3_CONNECT_TIMEOUT_SECONDS", "5"))
        read_timeout = float(os.getenv("NOYRA_ARCHIVE_S3_READ_TIMEOUT_SECONDS", "20"))
        operation_timeout = float(os.getenv("NOYRA_ARCHIVE_S3_OPERATION_TIMEOUT_SECONDS", "30"))
        client = boto3.client(
            "s3",
            endpoint_url=endpoint,
            region_name=region,
            config=Config(
                connect_timeout=connect_timeout,
                read_timeout=read_timeout,
                retries={"max_attempts": 0, "mode": "standard"},
                max_pool_connections=4,
            ),
        )
        return cls(
            client,
            bucket=bucket,
            prefix=os.getenv("NOYRA_ARCHIVE_S3_PREFIX", ""),
            attempts=int(os.getenv("NOYRA_ARCHIVE_S3_ATTEMPTS", "3")),
            server_side_encryption=os.getenv("NOYRA_ARCHIVE_S3_SSE", "AES256"),
            kms_key_id=os.getenv("NOYRA_ARCHIVE_S3_KMS_KEY_ID") or None,
            endpoint_url=endpoint,
            region_name=region,
            account_id=account_id,
            operation_timeout_seconds=operation_timeout,
            readiness_ttl_seconds=float(os.getenv("NOYRA_ARCHIVE_S3_READINESS_TTL_SECONDS", "60")),
            circuit_failure_threshold=int(os.getenv("NOYRA_ARCHIVE_S3_CIRCUIT_FAILURES", "3")),
            circuit_cooldown_seconds=float(
                os.getenv("NOYRA_ARCHIVE_S3_CIRCUIT_COOLDOWN_SECONDS", "30")
            ),
        )


def archive_provider_id(provider: ArchiveProvider) -> str:
    configured = getattr(provider, "provider_id", None)
    if isinstance(configured, str) and configured.strip():
        return configured
    name = getattr(provider, "name", type(provider).__name__)
    return content_hash({"provider": str(name)})


def get_archive_payload(provider: ArchiveProvider, object_key: str, *, max_bytes: int) -> bytes:
    if max_bytes < 1:
        raise ValueError("archive read limit must be positive")
    try:
        supports_limit = "max_bytes" in inspect.signature(provider.get).parameters
    except (TypeError, ValueError):
        supports_limit = False
    if supports_limit:
        payload = provider.get(object_key, max_bytes=max_bytes)
    else:
        payload = provider.get(object_key)
    if len(payload) > max_bytes:
        raise PayloadLimitError("archive object exceeds the configured read limit")
    return payload
