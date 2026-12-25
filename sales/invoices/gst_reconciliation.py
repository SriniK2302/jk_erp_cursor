"""
Books invoices to GSTR-1 for one FY, joined on the invoice number, and on the links a user has recorded.

A filing with no such number in the books, and an invoice with no such number in GSTR-1, are shown as they
are: this module never decides that two different numbers are the same bill. Only a user does (GstInvoiceLink).
Books FY = FY of ``inv_date``; GSTR-1 FY = FY of the invoice date filed.
"""

from __future__ import annotations

import re
from collections import defaultdict
from datetime import date
from decimal import Decimal

from django.db import transaction
from django.db.models import Q

from gl.fiscal_years.fy_calendar import fy_no_from_calendar_date
from sales.clients.models import Client, ClientGst

from .models import GstInvoiceLink, GstPortalInvoice, InvRctMap, Invoice, InvoiceServiceLine

GST_START = date(2017, 7, 1)
ZERO = Decimal("0")
ALL_YEARS = "All years"


def _number_key(inv_no: str) -> str:
    """FY2024-X-001, 2024-X-001 and FY24-X-001 are the same invoice number."""
    return re.sub(r"^(FY)?(20)?(\d\d)[-=]", r"\3-", inv_no.strip().upper())


def match_invoices(books: list[dict], filed: list[dict], links: dict) -> list[tuple[dict, list[dict]]]:
    """Each filed invoice with its books invoices: the one of the same number, and those a user linked to it.

    links: invoice pk -> filed pk. A number filed again finds no invoice by number the second time.
    """
    linked = defaultdict(list)
    by_number = {}
    for inv in books:
        if inv["pk"] in links:
            linked[links[inv["pk"]]].append(inv)
        elif by_number.setdefault(_number_key(inv["no"]), inv) is not inv:
            raise ValueError(f"Two invoices in the books have the same number: {inv['no']}.")
    matched = []
    for row in filed:
        same_number = by_number.pop(_number_key(row["no"]), None)
        matched.append((row, ([same_number] if same_number else []) + linked[row["pk"]]))
    return matched


def _same_bill_facts(row: dict, inv: dict) -> bool:
    return row["gstin"] in inv["gstins"] and (inv["date"], inv["value"]) == (row["date"], row["value"])


def compare_without_gstin(books: list[dict], totals: list[dict]) -> list[dict]:
    """Clients without GSTIN are filed as one total a return: compare the sums, one row for each quarter that differs."""
    quarter = lambda d: date(d.year, (d.month - 1) // 3 * 3 + 1, 1)
    rows = []
    for start in sorted({quarter(r["date"]) for r in books + totals}):
        invs = [i for i in books if quarter(i["date"]) == start]
        in_books = sum((i["value"] for i in invs), ZERO)
        filed = sum((t["value"] for t in totals if quarter(t["date"]) == start), ZERO)
        if filed == in_books:
            continue
        rows.append(
            {
                "no": f"{start:%b} to {start.replace(month=start.month + 2):%b %Y}",
                "date": None,
                "client": ", ".join(i["no"] for i in invs) or "No invoices in books",
                "value": filed - in_books,
                "note": f"Books {in_books:,.2f}, GSTR-1 {filed:,.2f}",
            }
        )
    return rows


def filed_under_other_date(matched) -> list[dict]:
    """Matched invoices whose date in the books is not the date filed, each with the date filed."""
    return [{**inv, "gst_date": row["date"]} for row, invs in matched for inv in invs if inv["date"] != row["date"]]


def reconcile(fy_no: str, books: list[dict], filed: list[dict], totals: list[dict], links: dict) -> dict:
    """The statement for one FY or ALL_YEARS, from 1-Jul-2017: books total, each reconciling line, GSTR-1 total."""
    year = fy_no_from_calendar_date
    in_fy = lambda d: fy_no in (ALL_YEARS, year(d))
    booked = [i for i in books if in_fy(i["date"])]
    matched = match_invoices(books, filed, links)
    used = {inv["no"] for _, invs in matched for inv in invs}
    open_books = [i for i in booked if i["no"] not in used]
    other_date = filed_under_other_date(matched)
    other_year = [i for i in other_date if year(i["date"]) != year(i["gst_date"])]
    filed_numbers = defaultdict(int)
    only_filed, value_differs, gstin_differs = [], [], []
    for row, invs in matched:
        number = _number_key(row["no"])
        filed_numbers[number] += 1
        if not in_fy(row["date"]):
            continue
        if not invs:
            # information for the person who decides; it changes no figure
            alike = [i for i in books if i["no"] not in used and _same_bill_facts(row, i)]
            only_filed.append({**row, "alike": alike, "again": filed_numbers[number] > 1})
            continue
        in_books = sum(i["value"] for i in invs)
        if row["value"] != in_books:
            note = f"Books {in_books:,.2f}, GSTR-1 {row['value']:,.2f}"
            names = ", ".join(i["no"] for i in invs)
            value_differs.append({**row, "client": f"{invs[0]['client']}: {names}", "value": row["value"] - in_books, "note": note})
        for inv in invs:
            if row["gstin"] not in inv["gstins"]:
                note = f"Books {', '.join(sorted(inv['gstins'])) or 'none'}, GSTR-1 {row['gstin']}"
                gstin_differs.append({**inv, "note": note})

    if fy_no == ALL_YEARS:
        other_year_lines = [("other_date", "Raised in one year, included in GSTR-1 of another year", 0, other_year)]
    else:
        other_year_lines = [
            (
                "other_date",
                "Less: raised in this year, included in GSTR-1 of another year",
                -1,
                [i for i in other_year if in_fy(i["date"])],
            ),
            (
                "other_date",
                "Add: raised in another year, included in GSTR-1 of this year",
                1,
                [i for i in other_year if in_fy(i["gst_date"])],
            ),
        ]
    lines = [
        ("not_filed", "Less: raised but not included in GSTR-1", -1, [i for i in open_books if i["gstins"]]),
        *other_year_lines,
        ("only_filed", "Add: only in GSTR-1, not in books", 1, only_filed),
        (
            "plain",
            "Clients without GSTIN: GSTR-1 total against books total",
            1,
            compare_without_gstin(
                [i for i in open_books if not i["gstins"]], [t for t in totals if in_fy(t["date"])]
            ),
        ),
        ("value_differs", "Matched invoices, different value in GSTR-1", 1, value_differs),
    ]
    lines = [
        {
            "kind": kind,
            "label": label,
            "amount": sum((sign * r["value"] for r in rows), ZERO),
            "count": len(rows),
            "rows": rows,
        }
        for kind, label, sign, rows in lines
        if rows
    ]
    books_total = sum((i["value"] for i in booked), ZERO)
    gst_rows = [r for r in filed + totals if in_fy(r["date"])]
    gst_total = sum((r["value"] for r in gst_rows), ZERO)
    same_year = [i for i in other_date if in_fy(i["date"]) and year(i["date"]) == year(i["gst_date"])]
    return {
        "books_total": books_total,
        "books_count": len(booked),
        "lines": lines,
        "gst_total": gst_total,
        "gst_count": len(gst_rows),
        "linked": [
            {**row, "invs": invs, "books_value": sum(i["value"] for i in invs)}
            for row, invs in matched
            if in_fy(row["date"]) and any(i["pk"] in links for i in invs)
        ],
        "notices": [
            {"kind": kind, "label": label, "rows": rows}
            for kind, label, rows in (
                ("other_date", "Same year, another date in GSTR-1 (no effect on the total)", same_year),
                ("gstin", "Same invoice number, different GSTIN in GSTR-1 (no effect on the total)", gstin_differs),
            )
            if rows
        ],
        "unexplained": gst_total - books_total - sum(line["amount"] for line in lines),
    }


def _load() -> tuple[list[dict], list[dict], list[dict], set, dict]:
    gstins = defaultdict(set)
    for client_id, gstn in ClientGst.objects.values_list("client_id", "gstn"):
        gstins[client_id].add(gstn)
    books = [
        {
            "pk": pk,
            "no": no,
            "date": d,
            "value": tv,
            "client_id": client_id,
            "client": name,
            "gstins": gstins[client_id] | ({gstn} if len(gstn) == 15 else set()),  # some clients hold "NA"
        }
        for pk, no, d, tv, client_id, name, gstn in Invoice.objects.filter(invoice_date__gte=GST_START)
        .order_by("invoice_date", "invoice_no")
        .values_list(
            "pk", "invoice_no", "invoice_date", "inv_taxable_value", "client_id", "client__client_name", "client__billing_gstn"
        )
    ]
    filed, totals = [], []
    periods = set()
    for r in GstPortalInvoice.objects.filed().order_by("inv_date", "inv_no"):
        month = date(int(r.period[2:]), int(r.period[:2]), 1)
        periods.add(month)
        if r.doc_type != "B2CS":
            filed.append({"pk": r.pk, "no": r.inv_no, "date": r.inv_date, "value": r.taxable, "gstin": r.ctin})
        elif r.taxable:
            totals.append({"no": f"{month:%b %Y} return", "date": month, "value": r.taxable, "client": "", "note": ""})
    links = dict(GstInvoiceLink.objects.live().values_list("invoice_id", "gst_invoice_id"))
    return books, filed, totals, periods, links


def gst_reconciliation_orchestrator(fy) -> dict:
    books, filed, totals, periods, links = _load()
    result = reconcile(fy.fy_no, books, filed, totals, links)
    for row in result["linked"]:
        row["links"] = GstInvoiceLink.objects.live().filter(gst_invoice_id=row["pk"]).select_related("invoice", "linked_by")
    result["periods"] = [f"{m:%b %Y}" for m in sorted(periods) if fy.start_date <= m <= fy.end_date]
    return result


@transaction.atomic
def use_filed_dates_orchestrator(invoice_pks: set[int]) -> int:
    """Give the chosen invoices the date filed. The date comes from GSTR-1 again, never from the page."""
    books, filed, _, _, links = _load()
    chosen = [i for i in filed_under_other_date(match_invoices(books, filed, links)) if i["pk"] in invoice_pks]
    for row in chosen:
        inv = Invoice.objects.use_filed_date(row["pk"], row["gst_date"])
        InvRctMap.objects.copy_invoice_date(inv)
    return len(chosen)


@transaction.atomic
def add_filed_invoice_orchestrator(filed_pk: int, service, user) -> Invoice:
    """Add to the books one invoice that is only in GSTR-1. ValueError says why it cannot be added."""
    books, filed, _, _, links = _load()
    if not any(row["pk"] == filed_pk and not invs for row, invs in match_invoices(books, filed, links)):
        raise ValueError("This invoice is already in the books.")
    row = GstPortalInvoice.objects.get(pk=filed_pk)
    if Invoice.objects.filter(invoice_no=row.inv_no).exists():
        raise ValueError(f"Invoice no {row.inv_no} is already used in the books for another invoice.")
    clients = Client.objects.filter(
        Q(billing_gstn=row.ctin) | Q(pk__in=ClientGst.objects.filter(gstn=row.ctin).values("client_id"))
    )
    if len(clients) != 1:
        raise ValueError(f"{len(clients)} clients have GSTIN {row.ctin}. Exactly one client must have it.")
    inv = Invoice.objects.add_filed(row, clients[0], service, user)
    service_row = {"line_type": "Service", "percentage": 100, "item_amount": row.taxable}
    InvoiceServiceLine.replace(inv, [service_row, *row.tax_rows()])
    return inv


def filed_invoice_orchestrator(filed_pk: int) -> dict | None:
    """One GSTR-1 invoice, its books invoices, and the client's invoices that are in no filing. None if not filed."""
    books, filed, _, _, links = _load()
    matched = match_invoices(books, filed, links)
    found = next(((row, invs) for row, invs in matched if row["pk"] == filed_pk), None)
    if found is None:
        return None
    row, invs = found
    used = {i["pk"] for _, group in matched for i in group}
    in_books = sum((i["value"] for i in invs), ZERO)
    fy_no = fy_no_from_calendar_date(row["date"])
    open_books = [i for i in books if i["pk"] not in used and row["gstin"] in i["gstins"]]
    return {
        "row": row,
        "fy_no": fy_no,
        "invs": [{**i, "how": "Linked" if i["pk"] in links else "Same invoice number"} for i in invs],
        "in_books": in_books,
        "difference": row["value"] - in_books,
        "open_books": open_books,
        "open_groups": [
            ("same", [i for i in open_books if fy_no_from_calendar_date(i["date"]) == fy_no]),
            ("other", [i for i in open_books if fy_no_from_calendar_date(i["date"]) != fy_no]),
        ],
        "history": GstInvoiceLink.objects.filter(gst_invoice_id=filed_pk).select_related("invoice", "linked_by", "removed_by"),
    }


@transaction.atomic
def link_invoices_orchestrator(filed_pk: int, invoice_pks: set[int], reason: str, user) -> int:
    """Record the user's decision. ValueError says what is missing."""
    filed = filed_invoice_orchestrator(filed_pk)
    if filed is None:
        raise ValueError("This GSTR-1 invoice is not found.")
    if not invoice_pks:
        raise ValueError("Select at least one invoice.")
    if not reason.strip():
        raise ValueError("Write the reason.")
    if not invoice_pks <= {i["pk"] for i in filed["open_books"]}:
        raise ValueError("A selected invoice is already matched. Open the page again and select.")
    return len(GstInvoiceLink.objects.link(filed_pk, sorted(invoice_pks), reason.strip(), user))


def link_alike_orchestrator(filed_pk: int, invoice_pk: int, user) -> str:
    """The user says this one invoice is the bill filed. The reason recorded is only what both tables show."""
    filed = filed_invoice_orchestrator(filed_pk)
    inv = next((i for i in filed["open_books"] if i["pk"] == invoice_pk), None) if filed else None
    if inv is None or filed["invs"] or not _same_bill_facts(filed["row"], inv):
        raise ValueError("This invoice can no longer be linked here. Open the page again.")
    row = filed["row"]
    reason = f"Same GSTIN, date and value. Number in GSTR-1 is {row['no']}, in books {inv['no']}."
    link_invoices_orchestrator(filed_pk, {invoice_pk}, reason, user)
    return f"GSTR-1 {row['no']} is linked to {inv['no']}."


def remove_link_orchestrator(link_pk: int, user) -> None:
    if not GstInvoiceLink.objects.remove(link_pk, user):
        raise ValueError("This link is already removed.")
