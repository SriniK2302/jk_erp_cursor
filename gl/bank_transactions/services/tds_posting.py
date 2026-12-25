"""
Move the client's side of a TDS journal from the client's own account to the Client Control Account.

The narration, "TDS on <receipt no.>", gives the receipt; its TDS in inv_rct_map must equal the journal's credit.
When more TDS is mapped to a receipt later, the difference is posted as one more journal of the same receipt and date.
"""

from django.core.exceptions import ValidationError
from django.db import transaction

from config.models import SalesLedgerSettings
from gl.journal.models import GlHeader, GlLine
from gl.journal.posting import (
    GlAuthorisedVoucherChange,
    GlAuthorisedVoucherLineSpec,
    GlAuthorisedVoucherPosting,
    GlTbDeltaPosting,
)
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
    def post(self, *, pks, user) -> tuple[int, float]:
        """Returns (entries posted, their credit). All or none; the debits, the client and the amounts of a journal stay."""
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
            if row["is_difference"]:
                self._post_difference(row, user)
            else:
                GlAuthorisedVoucherChange().replace_accounts(
                    header=header, accounts={row["credit"].line_no: self._control.account_code}
                )
            moved, total = moved + 1, total + row["credit_amount"]
        return moved, total

    def _rows(self, headers) -> list[dict]:
        rows = [self._row(header) for header in headers]
        receipts = {r.rct_ref: r for r in Receipt.objects.filter(rct_ref__in=[row["rct_ref"] for row in rows])}
        map_tds = InvRctMap.objects.tds_by_receipt(receipts.values())
        in_gl = GlHeader.objects.tds_in_gl([row["header"].narration for row in rows])
        shown = []
        for row in rows:
            receipt = receipts.get(row["rct_ref"])
            row["map_tds"] = map_tds.get(receipt.pk, 0) if receipt else 0
            row["in_gl"] = in_gl.get(row["header"].narration, 0)
            row["problem"] = self._problem(row, receipt)
            shown.append(row)
            if row["is_posted"] and not row["problem"] and row["map_tds"] > row["in_gl"]:
                in_gl[row["header"].narration] = row["map_tds"]  # one difference for a receipt with several journals
                shown.append(self._difference_row(row))
        return shown

    @staticmethod
    def _difference_row(row) -> dict:
        """The entry still to be made for a posted journal: same receipt, date and accounts."""
        amount = row["map_tds"] - row["in_gl"]
        debit = row["debits"][0]
        return row | {
            "is_posted": False,
            "is_difference": True,
            "credit_amount": amount,
            "debits": [GlLine(account=debit.account, amount=amount)],
            "problem": "the journal has two debit accounts, so the account of the difference is not known." if len(row["debits"]) > 1 else "",
        }

    @staticmethod
    def _post_difference(row, user) -> None:
        header = row["header"]
        amount = row["credit_amount"]
        ym = f"M{header.tran_date:%y%m}"  # the receipt's own entry can hold the old format
        GlTbDeltaPosting().execute(
            header=GlAuthorisedVoucherPosting().execute(
                tran_date=header.tran_date,
                tran_id=GlHeader.objects.next_tds_tran_id(),
                source=header.source,
                narration=header.narration,
                header_ym=ym,
                line_specs=[
                    GlAuthorisedVoucherLineSpec(account=account, amount=signed, line_description=header.narration, ym=ym, client_id=client_id)
                    for account, signed, client_id in (
                        (row["debits"][0].account, amount, None),
                        (row["credit"].account, -amount, row["client_id"]),
                    )
                ],
                created_by=user,
                fy=header.fy,
                book=header.book,
            )
        )

    @staticmethod
    def _problem(row, receipt) -> str:
        if row["client_id"] is None:
            return "it needs one credit line with a client."
        if receipt is None:
            return f"receipt {row['rct_ref']} is not in Receipts."
        if receipt.client.pk != row["client_id"]:
            return f"receipt {receipt.rct_ref} is of another client, {receipt.client.client_short_name}."
        if row["map_tds"] < row["in_gl"] or row["map_tds"] > row["in_gl"] and not row["is_posted"]:
            return f"TDS in inv_rct_map is {indian_amount(row['map_tds'])}, in GL {indian_amount(row['in_gl'])}."
        return ""

    def _row(self, header) -> dict:
        lines = list(header.lines.all())
        credits = [line for line in lines if line.amount < 0]
        credit = credits[0] if len(credits) == 1 else None
        return {
            "header": header,
            "is_difference": False,
            "rct_ref": header.narration.removeprefix("TDS on ").strip(),
            "debits": [line for line in lines if line.amount > 0],
            "credit": credit,
            "credit_amount": -credit.amount if credit else 0,
            "client_id": credit.client_id if credit else None,
            "is_posted": credit is not None and self._control is not None and credit.account_id == self._control.account_code,
        }
