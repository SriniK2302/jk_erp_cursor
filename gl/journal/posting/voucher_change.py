"""Change or remove an authorised entry together with its TB amounts."""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from ..models import GlHeader
from .tb_delta_posting import GlTbDeltaPosting


class GlAuthorisedVoucherChange:
    """
    The models refuse to edit an authorised entry, so these writes go through the queryset.

    Works on either book; only the firm's book (``GlHeader``) has TB tables.
    Only for a module that owns the entry and keeps its own record in step.
    """

    def __init__(self) -> None:
        self._tb_delta = GlTbDeltaPosting()

    @transaction.atomic
    def replace_accounts(self, *, header: GlHeader, accounts: dict[int, str]) -> None:
        """``accounts`` is line_no -> account code. Amounts stay as they are."""
        if isinstance(header, GlHeader):
            self._tb_delta.reverse(header=header)
        now = timezone.now()
        for line_no, code in accounts.items():
            header.lines.filter(line_no=line_no).update(account=code, updated_on=now)
        type(header).objects.filter(pk=header.pk).update(updated_on=now)
        if isinstance(header, GlHeader):
            self._tb_delta.execute(header=header)

    @transaction.atomic
    def replace_narration(self, *, header: GlHeader, narration: str) -> None:
        now = timezone.now()
        header.lines.update(line_description=narration[:500], updated_on=now)
        type(header).objects.filter(pk=header.pk).update(narration=narration, updated_on=now)
        header.narration = narration

    @transaction.atomic
    def remove(self, *, header: GlHeader) -> None:
        if isinstance(header, GlHeader):
            self._tb_delta.reverse(header=header)
        header.lines.all()._raw_delete(using="default")
        type(header).objects.filter(pk=header.pk)._raw_delete(using="default")
