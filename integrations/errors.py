"""Errors every provider (fake or real) raises in the same way, so callers handle them once."""


class NotFoundError(LookupError):
    """The email, thread, event or task does not exist for this owner.

    Deliberately the same whether the item is missing or belongs to someone
    else, so nobody can discover other owners' data by guessing IDs.
    """
