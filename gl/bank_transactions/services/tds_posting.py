"""
Move the client's side of a TDS journal from the client's own account to the Client Control Account.

The narration, "TDS on <receipt no.>", gives the receipt; its TDS in inv_rct_map must equal the journal's credit.
"""

from django.core.exceptions import ValidationError
from django.db import transaction

from config.models import SalesLedgerSettings
from gl.journal.models import GlHeader
from gl.journal.posting import GlAuthorisedVoucherChange
from sales.clients.models import Client
from sales.invoices.models import InvRctMap, Receipt

from ..templatetags.indian_numbers import indian_amount
from .journal_posting import FIRST_DATE


class TdsPostingOrchestrator:
    def __init__(self) -> None:
        self._control = SalesLedgerSettings.get_solo().sales_ledger_control_account

    def rows(self, *, start, end) -> list[dict]:
        """The TDS journals of the period, each with its client, amounts and accounts; saves nothing."""
        headers = GlHeader.objects.tds().filter(tran_date__range=(max(start, FIRST_DATE), end)).order_by("tran_date", "pk")
        rows = self._rows(headers.prefetch_related("lines__account"))
        clients = Client.objects.in_bulk({row["client_id"] for row in rows})
        for row in rows:
            client = clients.get(row["client_id"])
            row["client"] = client.client_short_name if client else ""
        return rows

    @transaction.atomic
    def post(self, *, pks) -> tuple[int, float]:
        """Returns (entries moved, their credit). All or none; the debits, the client and the amounts stay."""
        if self._control is None:
            raise ValidationError("Choose the Sales Ledger control account in Sales Ledger Settings first.")
        headers = list(
            GlHeader.objects.tds().select_for_update().filter(pk__in=pks, tran_date__gte=FIRST_DATE).prefetch_related("lines__account")
        )
        if not headers or len(headers) != len(set(pks)):
            raise ValidationError("Tick at least one TDS entry from FY26 onwards.")
        moved = total = 0
        for row in self._rows(headers):
            header = row["header"]
            if row["is_posted"]:
                continue
            if row["problem"]:
                raise ValidationError(f"{header.tran_id}: {row['problem']}")
            GlAuthorisedVoucherChange().replace_accounts(
                header=header, accounts={row["credit"].line_no: self._control.account_code}
            )
            moved, total = moved + 1, total + row["credit_amount"]
        return moved, total

    def _rows(self, headers) -> list[dict]:
        rows = [self._row(header) for header in headers]
        receipts = {r.rct_ref: r for r in Receipt.objects.filter(rct_ref__in=[row["rct_ref"] for row in rows])}
        map_tds = InvRctMap.objects.tds_by_receipt(receipts.values())
        for row in rows:
            receipt = receipts.get(row["rct_ref"])
            row["map_tds"] = map_tds.get(receipt.pk, 0) if receipt else 0
            row["problem"] = self._problem(row, receipt)
        return rows

    @staticmethod
    def _problem(row, receipt) -> str:
        if row["client_id"] is None:
            return "it needs one credit line with a client."
        if receipt is None:
            return f"receipt {row['rct_ref']} is not in Receipts."
        if receipt.client.pk != row["client_id"]:
            return f"receipt {receipt.rct_ref} is of another client, {receipt.client.client_short_name}."
        if row["map_tds"] != row["credit_amount"]:
            return (
                f"TDS in inv_rct_map is {indian_amount(row['map_tds'])}, "
                f"in the entry {indian_amount(row['credit_amount'])}."
            )
        return ""

    def _row(self, header) -> dict:
        lines = list(header.lines.all())
        credits = [line for line in lines if line.amount < 0]
        credit = credits[0] if len(credits) == 1 else None
        return {
            "header": header,
            "rct_ref": header.narration.removeprefix("TDS on ").strip(),
            "debits": [line for line in lines if line.amount > 0],
            "credit": credit,
            "credit_amount": -credit.amount if credit else 0,
            "client_id": credit.client_id if credit else None,
            "is_posted": credit is not None and self._control is not None and credit.account_id == self._control.account_code,
        }
