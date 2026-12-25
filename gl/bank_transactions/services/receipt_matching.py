"""Match money received in the firm's bank accounts with fee receipts, and link the two."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction

from gl.fiscal_years.models import FiscalYear
from sales.invoices.models import Receipt

from ..models import BankTransactionSource, SourceBankCashAc
from .journal_posting import FIRST_DATE

DATE_GAP = timedelta(days=5)
SHOW_TILES = {"matched": "Matched", "to_match": "To match", "no_receipt": "No receipt", "all": "All"}


class ReceiptMatchOrchestrator:
    """The screen only suggests; a link is saved only for the transactions the user ticks."""

    def screen(self, *, fy_param, show) -> dict:
        fiscal_years = list(FiscalYear.objects.filter(start_date__gte=FIRST_DATE).order_by("fy_no"))
        fy = next((y for y in fiscal_years if str(y.pk) == fy_param), None) or next(iter(fiscal_years), None)
        show = show if show in SHOW_TILES else "to_match"
        rows = self._rows(fy) if fy else []
        fees = Receipt.objects.fees()
        in_year = fees.filter(rct_date__range=(fy.start_date, fy.end_date)) if fy else fees.none()
        suggested = {receipt.pk for row in rows for receipt in row["candidates"]}
        return {
            "fiscal_years": fiscal_years,
            "selected_fy": fy,
            "show": show,
            "tiles": [
                (key, label, sum(key in ("all", row["state"]) for row in rows)) for key, label in SHOW_TILES.items()
            ],
            "rows": [row for row in rows if show in ("all", row["state"])],
            "receipts_total": sum(r.rct_amt for r in in_year),
            "matched_total": sum(r.rct_amt for r in in_year if r.bank_line_id),
            "without_bank": [
                r for r in in_year.filter(bank_line=None).select_related("client").order_by("rct_date", "pk")
                if r.pk not in suggested
            ],
        }

    @transaction.atomic
    def match(self, *, choices: dict[int, str]) -> int:
        """``choices``: bank line pk -> receipt pk as chosen on the screen. All or none."""
        lines = self._lock(choices)
        wanted = {int(pk) for pk in choices.values() if str(pk).isdigit()}
        receipts = {r.pk: r for r in Receipt.objects.fees().select_for_update().filter(pk__in=wanted).order_by("pk")}
        taken = set(Receipt.objects.filter(bank_line__in=lines).values_list("bank_line_id", flat=True))
        errors = []
        for line in lines:
            receipt = receipts.get(int(choices[line.pk])) if str(choices[line.pk]).isdigit() else None
            if line.pk in taken:
                problem = "it is matched already."
            elif receipt is None:
                problem = "choose the receipt."
            elif receipt.bank_line_id:
                problem = f"receipt {receipt.rct_ref} is matched with another transaction."
            elif not self._fits(line, receipt):
                problem = f"receipt {receipt.rct_ref} has another amount, or its date is more than {DATE_GAP.days} days away."
            else:
                receipt.link_bank_line(line)
                continue
            errors.append(f"{line.tran_date:%d-%m-%Y} {self._amount(line)}: {problem}")
        if errors:
            raise ValidationError(errors)
        return len(lines)

    @transaction.atomic
    def unmatch(self, *, pks) -> int:
        receipts = list(Receipt.objects.fees().select_for_update().filter(bank_line__in=self._lock(pks)))
        if not receipts:
            raise ValidationError("Tick at least one matched transaction.")
        for receipt in receipts:
            receipt.unlink_bank_line()
        return len(receipts)

    def _rows(self, fy) -> list[dict]:
        lines = list(self._bank_receipts().filter(tran_date__range=(fy.start_date, fy.end_date)).order_by("tran_date", "pk"))
        linked = {r.bank_line_id: r for r in Receipt.objects.filter(bank_line__in=lines).select_related("client")}
        by_amount = {}
        for receipt in (
            Receipt.objects.fees()
            .filter(bank_line=None, rct_date__range=(fy.start_date - DATE_GAP, fy.end_date + DATE_GAP))
            .select_related("client")
        ):
            by_amount.setdefault(receipt.rct_amt, []).append(receipt)
        rows = []
        for line in lines:
            receipt = linked.get(line.pk)
            found = [] if receipt else [r for r in by_amount.get(self._amount(line), []) if self._fits(line, r)]
            found.sort(key=lambda r: (abs(r.rct_date - line.tran_date), r.rct_ref))
            state = "matched" if receipt else "to_match" if found else "no_receipt"
            rows.append({"line": line, "receipt": receipt, "candidates": found, "state": state})
        self._choose(rows)
        return rows

    @staticmethod
    def _choose(rows) -> None:
        """
        Choose beforehand where a rule leaves one receipt for one transaction; the user chooses the others.

        First the client's name in the bank narration, then the same date, among the receipts still free.
        """
        for row in rows:
            row["chosen"] = None
        for fits in (
            lambda line, receipt: receipt.client.is_named_in(line.narration),
            lambda line, receipt: receipt.rct_date == line.tran_date,
        ):
            taken = {row["chosen"] for row in rows}
            free = [row for row in rows if row["chosen"] is None]
            options = [{r.pk for r in row["candidates"] if r.pk not in taken and fits(row["line"], r)} for row in free]
            for row, pks in zip(free, options):
                if len(pks) == 1 and sum(bool(pks & other) for other in options) == 1:
                    row["chosen"] = next(iter(pks))

    @staticmethod
    def _bank_receipts():
        """Money received in the firm's accounts from FY26; cards only take in our own payments and refunds."""
        cards = (SourceBankCashAc.AccountType.CREDIT_CARD, SourceBankCashAc.AccountType.CASH_CREDIT)
        return BankTransactionSource.objects.filter(
            source_ac__posting_book="JK", net_debit__gt=0, tran_date__gte=FIRST_DATE
        ).exclude(source_ac__account_type__in=cards)

    def _lock(self, pks) -> list[BankTransactionSource]:
        lines = list(self._bank_receipts().select_for_update(of=("self",)).filter(pk__in=list(pks)).order_by("pk"))
        if not lines or len(lines) != len(set(pks)):
            raise ValidationError("Tick at least one bank transaction.")
        return lines

    @staticmethod
    def _amount(line) -> Decimal:
        return Decimal(str(round(line.net_debit, 2))).quantize(Decimal("0.01"))

    def _fits(self, line, receipt) -> bool:
        return (
            receipt.rct_date is not None
            and receipt.rct_amt == self._amount(line)
            and abs(receipt.rct_date - line.tran_date) <= DATE_GAP
        )
