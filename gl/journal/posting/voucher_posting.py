"""Create an Authorised GL header + lines from neutral line specs (any source module)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Sequence

from django.core.exceptions import ValidationError

from config.models import ChartOfAccount

from ..models import GlHeader, gl_amount_rounded


@dataclass(frozen=True)
class GlAuthorisedVoucherLineSpec:
    """One journal leg; amounts use GL convention (debit +, credit −)."""

    account: ChartOfAccount
    amount: Decimal
    line_description: str = ""
    ym: str = ""
    rm_or: str | None = None
    value_ym: str | None = None
    client_id: int | None = None


class GlAuthorisedVoucherPosting:
    """
    Persists a new GL voucher in **Authorised** state.

    Caller supplies ``tran_id`` (e.g. Sales-1, PO-42), ``source``, narration, and balanced lines.
    Used by Sales, Purchases, Payroll, etc.; domain modules build ``GlAuthorisedVoucherLineSpec`` lists.
    """

    def __init__(self, *, header_model=GlHeader) -> None:
        self._header_model = header_model
        self._line_model = header_model._meta.get_field("lines").related_model

    def execute(
        self,
        *,
        tran_date,
        tran_id: str,
        source: str,
        narration: str,
        header_ym: str,
        line_specs: Sequence[GlAuthorisedVoucherLineSpec],
        created_by,
        fy: str | None = None,
        book: str | None = None,
    ) -> GlHeader:
        specs = list(line_specs)
        if not specs:
            raise ValidationError("GL voucher requires at least one line.")
        net = gl_amount_rounded(sum(gl_amount_rounded(s.amount) for s in specs))
        if net != Decimal("0"):
            raise ValidationError(
                f"GL lines do not balance (net {net}); cannot authorise voucher {tran_id!r}."
            )

        hdr = self._header_model.objects.create(
            tran_date=tran_date,
            tran_id=tran_id,
            source=source,
            narration=narration or "",
            ym=header_ym or "",
            line_count=0,
            status=GlHeader.Status.FRESH,
            created_by=created_by,
            fy=fy,
            book=book,
        )
        for i, spec in enumerate(specs, start=1):
            ym = spec.ym or ""
            rm = spec.rm_or if spec.rm_or is not None else ym
            vym = spec.value_ym if spec.value_ym is not None else ym
            self._line_model.objects.create(
                header=hdr,
                line_no=i,
                account=spec.account,
                line_description=spec.line_description or "",
                amount=gl_amount_rounded(spec.amount),
                ym=ym,
                rm_or=rm,
                value_ym=vym,
                client_id=spec.client_id,
            )
        hdr.line_count = len(specs)
        hdr.status = GlHeader.Status.AUTHORISED
        hdr.save(update_fields=["line_count", "status", "updated_on"])
        return hdr
