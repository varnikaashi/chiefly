"""Errors every provider (fake or real) raises in the same way, so callers handle them once."""


class NotFoundError(LookupError):
    """The email, thread, event or task does not exist for this owner.

    Deliberately the same whether the item is missing or belongs to someone
    else, so nobody can discover other owners' data by guessing IDs.
    """


class SendError(RuntimeError):
    """Sending (an email or an invite) failed. The message is a plain sentence for the owner,
    without any email content. `retryable` is True for passing problems (network, busy service).
    """

    def __init__(self, message: str, *, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable
