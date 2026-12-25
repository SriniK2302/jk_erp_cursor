"""Credit Notes list."""

from gl.fiscal_years.models import FiscalYear

from .models import CreditNote, Invoice


SHOW_TILES = {"posted": "Posted", "to_post": "To post", "all": "All"}


def credit_note_list_orchestrator(fy_param, show):
    """``fy_param`` is a financial year's pk; anything else means all years. ``show`` is a key of SHOW_TILES."""
    selected_fy = FiscalYear.objects.filter(pk=fy_param).first() if str(fy_param).isdigit() else None
    notes = CreditNote.objects.with_gl_entry().select_related("client")
    if show == "posted":
        notes = notes.posted()
    elif show == "to_post":
        notes = notes.to_post()
    else:
        show = "all"
    if selected_fy:
        notes = notes.filter(cn_fy=selected_fy.fy_no)
    return {
        "credit_notes": notes.order_by("-cn_date", "-cn_no"),
        "totals": notes.totals(),
        "fiscal_years": FiscalYear.objects.all(),
        "selected_fy": selected_fy,
        "show": show,
        "show_tiles": SHOW_TILES.items(),
    }


def show_credit_notes_on(invoices) -> list[Invoice]:
    """Sets ``cn_nos`` on each invoice."""
    numbers = CreditNote.objects.numbers_by_invoice()
    rows = list(invoices)
    for invoice in rows:
        invoice.cn_nos = numbers.get(invoice.invoice_no, [])
    return rows
