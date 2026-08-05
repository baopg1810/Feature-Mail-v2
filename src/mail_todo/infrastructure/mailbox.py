"""Provider-neutral mailbox errors and routing."""

from collections.abc import AsyncIterator, Mapping, Sequence

from mail_todo.application.contracts import SearchPage
from mail_todo.application.ports import MailboxConnectionRepository, MailboxPort
from mail_todo.domain import EmailEnvelope


class MailboxError(RuntimeError):
    error_code = "MAILBOX_ERROR"
    safe_message = "Không thể đọc hộp thư."


class MailboxNotConnectedError(MailboxError, LookupError):
    error_code = "MAILBOX_NOT_CONNECTED"
    safe_message = "Hộp thư chưa được kết nối."


class MailboxReauthRequiredError(MailboxError):
    error_code = "MAILBOX_REAUTH_REQUIRED"
    safe_message = "Cần kết nối lại hộp thư."


class MailboxPermissionDeniedError(MailboxError):
    error_code = "MAILBOX_PERMISSION_DENIED"
    safe_message = "Tài khoản chưa cấp đủ quyền đọc email."


class MailboxRateLimitedError(MailboxError):
    error_code = "MAILBOX_RATE_LIMITED"
    safe_message = "Dịch vụ email đang giới hạn tần suất truy cập."


class MailboxTemporaryError(MailboxError):
    error_code = "MAILBOX_TEMPORARY_ERROR"
    safe_message = "Dịch vụ email tạm thời không khả dụng."


class ProviderRoutingMailboxAdapter:
    """Route each read-only mailbox operation by the stored connection provider."""

    def __init__(
        self,
        repository: MailboxConnectionRepository,
        adapters: Mapping[str, MailboxPort],
    ) -> None:
        self._repository = repository
        self._adapters = dict(adapters)

    async def _adapter(self, connection_id: str) -> MailboxPort:
        connection = await self._repository.get(connection_id)
        if connection is None or connection.status != "active":
            raise MailboxNotConnectedError(connection_id)
        adapter = self._adapters.get(connection.provider)
        if adapter is None:
            raise MailboxTemporaryError(f"Provider {connection.provider!r} is not configured")
        return adapter

    async def search_unread(
        self, connection_id: str, query: str, page_size: int, cursor: str | None = None
    ) -> SearchPage:
        adapter = await self._adapter(connection_id)
        return await adapter.search_unread(connection_id, query, page_size, cursor)

    async def get_thread(
        self, connection_id: str, thread_id: str
    ) -> Sequence[EmailEnvelope]:
        adapter = await self._adapter(connection_id)
        return await adapter.get_thread(connection_id, thread_id)

    async def download_attachment(
        self, connection_id: str, message_id: str, attachment_id: str, max_bytes: int
    ) -> AsyncIterator[bytes]:
        adapter = await self._adapter(connection_id)
        async for chunk in adapter.download_attachment(
            connection_id, message_id, attachment_id, max_bytes
        ):
            yield chunk
