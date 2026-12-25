"""Sequences journal, TB delta, and invoice-link posting inside one caller transaction."""

from __future__ import annotations

from django.core.exceptions import ValidationError
from django.db import transaction

from config.models import SalesLedgerSettings
from gl.bank_transactions.templatetags.indian_numbers import indian_amount
from gl.fiscal_years.models import FiscalYear
from gl.journal.models import GlHeader, GlLine
from gl.journal.posting import GlTbDeltaPosting

from ..models import CreditNote, Invoice, InvoiceStatus
from .invoice_gl_link_posting import InvoiceGlAuthorisedLinkPosting
from .sales_gl_journal_posting import SalesGlJournalPosting


class SalesInvoiceGlPostOrchestrator:
    """
    Runs discrete posting steps in order for each Fresh invoice.

    ``bulk_post_fresh_invoices_to_gl`` opens a single ``transaction.atomic()`` so all
    steps for all selected invoices commit or roll back together.
    """

    def __init__(self) -> None:
        self._journal = SalesGlJournalPosting()
        self._tb_delta = GlTbDeltaPosting()
        self._invoice_link = InvoiceGlAuthorisedLinkPosting()

    def post_fresh_invoice_to_gl(self, *, invoice: Invoice, user) -> GlHeader:
        """
        Create GL voucher, apply TB deltas, mark invoice Authorised. A credit note is never posted here.

        Caller must hold a row lock on the invoice (e.g. ``select_for_update`` inside ``atomic``).
        """
        self._ensure_invoice_postable(invoice)
        hdr = self._journal.execute(invoice=invoice, user=user)
        self._tb_delta.execute(header=hdr)
        self._invoice_link.execute(invoice=invoice, header=hdr)
        return hdr

    def post_credit_notes_to_gl(self, *, credit_note_pks: list, user) -> tuple[int, list[str]]:
        """Post credit notes whose invoices are already in GL, all or none. Returns (posted_count, error_messages)."""
        pks = {int(pk) for pk in credit_note_pks if str(pk).isdigit()}
        if not pks:
            return 0, ["No credit notes selected."]
        chosen = CreditNote.objects.filter(pk__in=pks)
        try:
            with transaction.atomic():
                # the invoices are locked first, so no credit note is posted twice
                list(Invoice.objects.filter(invoice_no__in=chosen.values("inv_no")).select_for_update().order_by("pk"))
                notes = list(chosen.with_gl_entry().order_by("cn_date", "cn_no"))
                for note in notes:
                    if note.why_not_postable:
                        raise ValidationError(
                            f"Nothing posted. Credit note {note.cn_no} cannot be posted: {note.why_not_postable}."
                        )
                    self._tb_delta.execute(
                        header=self._journal.execute_credit_note(invoice=note.invoice, credit_note=note, user=user)
                    )
            return len(notes), []
        except ValidationError as e:
            return 0, e.messages

    @staticmethod
    def _ensure_invoice_postable(invoice: Invoice) -> None:
        if invoice.why_not_postable:
            raise ValidationError(f"Invoice {invoice.invoice_no} cannot be posted: {invoice.why_not_postable}.")

    @staticmethod
    def _ensure_fees_not_in_gl(invoices: list[Invoice]) -> None:
        """Fees of the earlier books were posted when received. Refuse their invoices while those fees are in the ledger."""
        books = [i for i in invoices if i.status == InvoiceStatus.BOOKS]
        account = SalesLedgerSettings.get_solo().service_income_account
        for fy_no in sorted({i.inv_fy for i in books}):
            fy = FiscalYear.objects.get(fy_no=fy_no)
            fees = GlLine.objects.balance(account, fy.start_date, fy.end_date, except_source=GlHeader.Source.SALES)
            if fees:
                side = "Cr" if fees < 0 else "Dr"
                raise ValidationError(
                    f"Nothing posted. {fy_no} fees are already in GL from receipts: {side} {account.account_name} "
                    f"{indian_amount(abs(fees))}. Reverse those entries first, else the fees are counted twice."
                )

    def bulk_post_fresh_invoices_to_gl(
        self, *, invoice_pks: list[int], user
    ) -> tuple[int, list[str]]:
        """
        Post all given invoices in one transaction (all succeed or none).

        Returns (posted_count, error_messages). On any error, rolls back and returns (0, [msg, ...]).
        """
        pks = sorted({int(pk) for pk in invoice_pks if str(pk).isdigit()})
        if not pks:
            return 0, ["No invoices selected."]

        try:
            with transaction.atomic():
                qs = (
                    Invoice.objects.filter(pk__in=pks)
                    .select_for_update()
                    .order_by("invoice_date", "pk")
                )
                invoices = list(qs)
                if len(invoices) != len(pks):
                    missing = set(pks) - {i.pk for i in invoices}
                    raise ValidationError(f"Unknown invoice id(s): {sorted(missing)}")

                self._ensure_fees_not_in_gl(invoices)
                for inv in invoices:
                    self.post_fresh_invoice_to_gl(invoice=inv, user=user)
            return len(invoices), []
        except ValidationError as e:
            msgs = list(getattr(e, "messages", []) or []) or [str(e)]
            return 0, msgs
        except Exception as e:
            return 0, [str(e)]
