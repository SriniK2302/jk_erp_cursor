"""
Fees are income when received, so on the last day of a year Client Control holds no client balance. Two postings do this:

- the unpaid part of each invoice in the ledger is taken out, and put back on the first day of the next year;
- an invoice of the earlier books (never posted) enters the ledger for the part received in the year.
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
from .sales_gl_journal_posting import invoice_legs, ym_from_invoice_date

SHOW_TILES = {"posted": "Posted", "to_post": "To post", "all": "All"}


class YearEndInvoicesOrchestrator:
    """The screen, the checks, posting and removal. A subclass says which invoices, how much, and which entries."""

    title = amount_label = ""

    def __init__(self) -> None:
        self._voucher = GlAuthorisedVoucherPosting()
        self._change = GlAuthorisedVoucherChange()
        self._tb_delta = GlTbDeltaPosting()

    def _amounts(self, fy) -> dict[int, tuple[Decimal, Decimal]]:
        """Invoice pk -> (received, amount to post). May hold invoices with nothing to post."""
        raise NotImplementedError

    def _entries(self, fy, invoice_no) -> list[dict]:
        """tran_id, day, sign (+1 as the invoice, -1 the other way round) and narration of each entry."""
        raise NotImplementedError

    def screen(self, *, fy_param, show) -> dict:
        years = list(FiscalYear.objects.filter(start_date__gte=GL_FROM, end_date__lt=timezone.localdate()).order_by("-fy_no"))
        fy = next((y for y in years if str(y.pk) == fy_param), None) or next(iter(years), None)
        rows = self.rows(fy=fy) if fy else []
        show = show if show in SHOW_TILES else "to_post"
        if show != "all":
            rows = [row for row in rows if bool(row["headers"]) == (show == "posted")]
        return {
            "title": self.title,
            "amount_label": self.amount_label,
            "fiscal_years": years,
            "selected_fy": fy,
            "posting": self.posting(fy) if fy else "",
            "show": show,
            "show_tiles": SHOW_TILES.items(),
            "rows": rows,
            "totals": {key: sum(row[key] for row in rows) for key in ("amount", "fees", "taxes")},
        }

    def rows(self, *, fy, invoice_pks=None) -> list[dict]:
        """Invoices with an amount to post for ``fy``, or already posted. Saves nothing."""
        amounts = self._amounts(fy)
        invoices = list(
            Invoice.objects.filter(pk__in=amounts if invoice_pks is None else set(amounts) & set(invoice_pks))
            .select_related("client", "posted_gl_header")
            .prefetch_related("posted_gl_header__lines__account")
            .order_by("client__client_short_name", "invoice_date", "invoice_no")
        )
        wanted = {i.pk: [entry["tran_id"] for entry in self._entries(fy, i.invoice_no)] for i in invoices}
        found = {
            header.tran_id: header
            for header in GlHeader.objects.filter(
                source=GlHeader.Source.SALES, tran_id__in=[tran_id for ids in wanted.values() for tran_id in ids]
            ).prefetch_related("lines")
        }
        rows = []
        for invoice in invoices:
            received, amount = amounts[invoice.pk]
            headers = [found[tran_id] for tran_id in wanted[invoice.pk] if tran_id in found]
            if amount <= 0 and not headers:
                continue
            legs = invoice.posted_gl_header.lines.all() if invoice.posted_gl_header else invoice_legs(invoice)
            gross = sum(leg.amount for leg in legs if leg.amount > 0)
            parts = self._part_of_legs(legs, gross=gross, amount=amount)
            posted = sum(leg.amount for header in headers[:1] for leg in header.lines.all() if leg.amount > 0)
            rows.append(
                {
                    "invoice": invoice,
                    "gross": gross,
                    "received": received,
                    "amount": amount,
                    "legs": parts,
                    "fees": -parts[1][1],
                    "taxes": -sum(part for _, part in parts[2:]),
                    "headers": headers,
                    "problem": (
                        f"Posted for {indian_amount(posted)}, now {indian_amount(amount)}: remove the entries and post again."
                        if headers and posted != amount
                        else ""
                    ),
                }
            )
        return rows

    @staticmethod
    def _part_of_legs(legs, *, gross, amount) -> list[tuple]:
        """
        The invoice's own entry, client first, in the ratio amount / gross; the fees take the rounding.

        [(leg, part)]: client, fees, then the taxes, as an invoice is posted.
        """
        parts = [money2(Decimal(leg.amount) * amount / gross) for leg in legs]
        parts[1] -= sum(parts)
        return list(zip(legs, parts))

    @transaction.atomic
    def post(self, *, fy, invoice_pks, user) -> tuple[int, Decimal]:
        """All entries of each invoice; all or none."""
        rows = self._chosen(fy, invoice_pks)
        for row in rows:
            invoice_no = row["invoice"].invoice_no
            if row["headers"]:
                raise ValidationError(f"{invoice_no} is already posted here for {fy.fy_no}.")
            for entry in self._entries(fy, invoice_no):
                self._post_entry(row["legs"], user=user, **entry)
        return len(rows), sum(row["amount"] for row in rows)

    @transaction.atomic
    def remove(self, *, fy, invoice_pks) -> int:
        """Take all entries of each invoice out again."""
        rows = self._chosen(fy, invoice_pks)
        for row in rows:
            if not row["headers"]:
                raise ValidationError(f"{row['invoice'].invoice_no} has no entry here for {fy.fy_no}.")
            for header in row["headers"]:
                self._change.remove(header=header)
        return len(rows)

    def _chosen(self, fy, invoice_pks) -> list[dict]:
        pks = {int(pk) for pk in invoice_pks if str(pk).isdigit()}
        # locked first, so no invoice is posted twice
        list(Invoice.objects.filter(pk__in=pks).select_for_update().order_by("pk"))
        rows = self.rows(fy=fy, invoice_pks=pks)
        if not pks or len(rows) != len(pks):
            raise ValidationError("Tick at least one invoice of the list.")
        return rows

    def _post_entry(self, legs, *, tran_id, day, sign, narration, user) -> None:
        fy = fiscal_year_for_tran_date(day)
        if fy is None:
            raise ValidationError(f"Add the financial year of {day:%d-%m-%Y} first.")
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
                    account=leg.account, amount=sign * part, line_description=narration, ym=ym, client_id=leg.client_id
                )
                for leg, part in legs
            ],
            created_by=user,
            fy=fy.fy_no,
        )
        self._tb_delta.execute(header=header)


class YearEndUnpaidInvoicesOrchestrator(YearEndInvoicesOrchestrator):
    title = "Unpaid Invoices at Year End"
    amount_label = "Unpaid"

    def posting(self, fy) -> str:
        return f"reversal on {fy.end_date:%d-%m-%Y}, posted again on {fy.end_date + timedelta(days=1):%d-%m-%Y}"

    def _amounts(self, fy):
        invoices = Invoice.objects.in_gl_up_to(fy.end_date)
        received = InvRctMap.objects.received_by_invoice(invoices, up_to=fy.end_date)
        credited = CreditNote.objects.posted_gross_by_invoice(up_to=fy.end_date)
        amounts = {}
        for pk, invoice_no, gross in invoices.values_list("pk", "invoice_no", "inv_gross"):
            paid = received.get(pk, 0)
            amounts[pk] = (paid, gross - paid - credited.get(invoice_no, 0))
        return amounts

    def _entries(self, fy, invoice_no):
        end = fy.end_date
        return [
            {
                "tran_id": f"Reversal {fy.fy_no} {invoice_no}", "day": end, "sign": -1,
                "narration": f"Unpaid on {end:%d-%m-%Y}, reversed: inv no. {invoice_no}",
            },
            {
                "tran_id": f"Repost {fy.fy_no} {invoice_no}", "day": end + timedelta(days=1), "sign": 1,
                "narration": f"Unpaid on {end:%d-%m-%Y}, posted again: inv no. {invoice_no}",
            },
        ]


class EarlierInvoicesReceivedOrchestrator(YearEndInvoicesOrchestrator):
    title = "Earlier Invoices Received in the Year"
    amount_label = "To post"

    def posting(self, fy) -> str:
        return f"fees and GST received in {fy.fy_no}, on {fy.end_date:%d-%m-%Y}"

    def _amounts(self, fy):
        """Those already posted here stay in the list even after the match with the receipt is taken off."""
        invoices = Invoice.objects.earlier_books()
        received = InvRctMap.objects.received_by_invoice(invoices, since=fy.start_date, up_to=fy.end_date)
        prefix = self._entries(fy, "")[0]["tran_id"]
        posted = [t[len(prefix):] for t in GlHeader.objects.filter(tran_id__startswith=prefix).values_list("tran_id", flat=True)]
        pks = set(received) | set(invoices.filter(invoice_no__in=posted).values_list("pk", flat=True))
        return {pk: (received.get(pk, 0), received.get(pk, 0)) for pk in pks}

    def _entries(self, fy, invoice_no):
        return [
            {
                "tran_id": f"Received {fy.fy_no} {invoice_no}", "day": fy.end_date, "sign": 1,
                "narration": f"Received in {fy.fy_no}: inv no. {invoice_no}",
            }
        ]
