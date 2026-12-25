"""
Fees are income when received. At the year end the unpaid part of each posted invoice is taken out of the ledger,
and put back on the first day of the next year. The two entries are always posted and removed together.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from gl.bank_transactions.templatetags.indian_numbers import indian_amount
from gl.fiscal_years.models import FiscalYear
from gl.journal.models import GlHeader
from gl.journal.posting import (
    GlAuthorisedVoucherChange,
    GlAuthorisedVoucherLineSpec,
    GlAuthorisedVoucherPosting,
    GlTbDeltaPosting,
)
from gl.journal.tb_sync import fiscal_year_for_tran_date

from ..invoice_lines import money2
from ..models import CreditNote, InvRctMap, Invoice
from ..models.invoice import GL_FROM
from .sales_gl_journal_posting import ym_from_invoice_date

SHOW_TILES = {"posted": "Posted", "to_post": "To post", "all": "All"}


def tran_ids(fy_no: str, invoice: Invoice) -> tuple[str, str]:
    """Of the reversal and of the repost."""
    return f"Reversal {fy_no} {invoice.invoice_no}", f"Repost {fy_no} {invoice.invoice_no}"


class YearEndUnpaidInvoicesOrchestrator:
    def __init__(self) -> None:
        self._voucher = GlAuthorisedVoucherPosting()
        self._change = GlAuthorisedVoucherChange()
        self._tb_delta = GlTbDeltaPosting()

    def screen(self, *, fy_param, show) -> dict:
        years = list(FiscalYear.objects.filter(start_date__gte=GL_FROM, end_date__lt=timezone.localdate()).order_by("-fy_no"))
        fy = next((y for y in years if str(y.pk) == fy_param), None) or next(iter(years), None)
        rows = self.rows(fy=fy) if fy else []
        show = show if show in SHOW_TILES else "to_post"
        if show != "all":
            rows = [row for row in rows if bool(row["headers"]) == (show == "posted")]
        return {
            "fiscal_years": years,
            "selected_fy": fy,
            "repost_date": fy.end_date + timedelta(days=1) if fy else None,
            "show": show,
            "show_tiles": SHOW_TILES.items(),
            "rows": rows,
            "totals": {key: sum(row[key] for row in rows) for key in ("unpaid", "fees", "taxes")},
        }

    def rows(self, *, fy, invoices=None) -> list[dict]:
        """Invoices in the ledger and unpaid on the last day of ``fy``, or already reversed on it. Saves nothing."""
        if invoices is None:
            invoices = Invoice.objects.in_gl_up_to(fy.end_date)
        invoices = list(
            invoices.select_related("client", "posted_gl_header")
            .prefetch_related("posted_gl_header__lines__account")
            .order_by("client__client_short_name", "invoice_date", "invoice_no")
        )
        received = InvRctMap.objects.received_by_invoice(invoices, up_to=fy.end_date)
        credited = CreditNote.objects.posted_gross_by_invoice(up_to=fy.end_date)
        wanted = [tran_id for invoice in invoices for tran_id in tran_ids(fy.fy_no, invoice)]
        found = {
            header.tran_id: header
            for header in GlHeader.objects.filter(source=GlHeader.Source.SALES, tran_id__in=wanted).prefetch_related("lines")
        }
        rows = []
        for invoice in invoices:
            legs = list(invoice.posted_gl_header.lines.all())
            gross = sum(leg.amount for leg in legs if leg.amount > 0)
            paid = received.get(invoice.pk, 0)
            unpaid = gross - paid - credited.get(invoice.invoice_no, 0)
            headers = [found[tran_id] for tran_id in tran_ids(fy.fy_no, invoice) if tran_id in found]
            if unpaid <= 0 and not headers:
                continue
            parts = self._unpaid_legs(legs, gross=gross, unpaid=unpaid)
            posted = sum(leg.amount for header in headers[:1] for leg in header.lines.all() if leg.amount > 0)
            rows.append(
                {
                    "invoice": invoice,
                    "gross": gross,
                    "paid": paid,
                    "unpaid": unpaid,
                    "legs": parts,
                    "fees": -parts[1][1],
                    "taxes": -sum(amount for _, amount in parts[2:]),
                    "headers": headers,
                    "problem": (
                        f"Posted for {indian_amount(posted)}, now unpaid {indian_amount(unpaid)}: remove the entries and post again."
                        if headers and posted != unpaid
                        else ""
                    ),
                }
            )
        return rows

    @staticmethod
    def _unpaid_legs(legs, *, gross, unpaid) -> list[tuple]:
        """
        The invoice's own entry, client first, in the ratio unpaid / gross; the fees take the rounding.

        [(leg, amount)]: client, fees, then the taxes, as the invoice was posted.
        """
        amounts = [money2(Decimal(leg.amount) * unpaid / gross) for leg in legs]
        amounts[1] -= sum(amounts)
        return list(zip(legs, amounts))

    @transaction.atomic
    def post(self, *, fy, invoice_pks, user) -> tuple[int, Decimal]:
        """Reversal on the last day of ``fy`` and repost on the next day, for each invoice; all or none."""
        repost_date = fy.end_date + timedelta(days=1)
        next_fy = fiscal_year_for_tran_date(repost_date)
        if next_fy is None:
            raise ValidationError(f"Add the financial year of {repost_date:%d-%m-%Y} first.")
        rows = self._chosen(fy, invoice_pks)
        for row in rows:
            number = row["invoice"].invoice_no
            if row["headers"]:
                raise ValidationError(f"{number} is already reversed for {fy.fy_no}.")
            reversal, repost = tran_ids(fy.fy_no, row["invoice"])
            self._post_entry(
                row, tran_id=reversal, day=fy.end_date, fy=fy, sign=-1, user=user,
                narration=f"Unpaid on {fy.end_date:%d-%m-%Y}, reversed: inv no. {number}",
            )
            self._post_entry(
                row, tran_id=repost, day=repost_date, fy=next_fy, sign=1, user=user,
                narration=f"Unpaid on {fy.end_date:%d-%m-%Y}, posted again: inv no. {number}",
            )
        return len(rows), sum(row["unpaid"] for row in rows)

    @transaction.atomic
    def remove(self, *, fy, invoice_pks) -> int:
        """Take both entries of each invoice out again."""
        rows = self._chosen(fy, invoice_pks)
        for row in rows:
            if not row["headers"]:
                raise ValidationError(f"{row['invoice'].invoice_no} is not reversed for {fy.fy_no}.")
            for header in row["headers"]:
                self._change.remove(header=header)
        return len(rows)

    def _chosen(self, fy, invoice_pks) -> list[dict]:
        pks = {int(pk) for pk in invoice_pks if str(pk).isdigit()}
        # locked first, so no invoice is reversed twice
        list(Invoice.objects.filter(pk__in=pks).select_for_update().order_by("pk"))
        rows = self.rows(fy=fy, invoices=Invoice.objects.in_gl_up_to(fy.end_date).filter(pk__in=pks))
        if not pks or len(rows) != len(pks):
            raise ValidationError(f"Tick at least one invoice unpaid on {fy.end_date:%d-%m-%Y}.")
        return rows

    def _post_entry(self, row, *, tran_id, day, fy, sign, narration, user) -> None:
        ym = ym_from_invoice_date(day)
        header = self._voucher.execute(
            tran_date=day,
            tran_id=tran_id,
            # Sales, like the invoice: other entries in the fees account stop the posting of invoices of the earlier books
            source=GlHeader.Source.SALES,
            narration=narration,
            header_ym=ym,
            line_specs=[
                GlAuthorisedVoucherLineSpec(
                    account=leg.account, amount=sign * amount, line_description=narration, ym=ym, client_id=leg.client_id
                )
                for leg, amount in row["legs"]
            ],
            created_by=user,
            fy=fy.fy_no,
        )
        self._tb_delta.execute(header=header)
