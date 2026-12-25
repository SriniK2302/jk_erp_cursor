import re
from datetime import date, datetime


from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import IntegrityError, InternalError, transaction
from django.db.models import Prefetch, Q
from django.db.models import Sum
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from urllib.parse import urlencode
from django.utils import timezone
from django.views.decorators.http import require_GET

from gl.bank_transactions.templatetags.indian_numbers import indian_amount
from gl.fiscal_years.fy_calendar import fy_no_from_calendar_date
from gl.fiscal_years.models import FiscalYear
from sales.clients.models import Client
from sales.services.models import Service
from sales.udins.models import Udin

from .forms import (
    InvUdinMapFormSet,
    InvoiceForm,
    persist_maps_and_lines,
    udin_choice_queryset_for_invoice,
)
from .invoice_lines import (
    build_invoice_lines_from_map_entries,
    gross_from_lines,
    money2,
    taxes_total_from_lines,
)
from .invoice_numbers import next_invoice_no
from .models import InvUdinMap, Invoice, InvoiceStatus
from .posting.year_end import EarlierInvoicesReceivedOrchestrator, YearEndUnpaidInvoicesOrchestrator
from .sales_gl_posting import bulk_post_fresh_invoices_to_gl, post_credit_notes_to_gl
from .gstr1_export import EXPORT_FORMATS, gstr1_export_http_response
from .gst_reconciliation import (
    ALL_YEARS,
    GST_START,
    add_filed_invoice_orchestrator,
    filed_invoice_orchestrator,
    gst_reconciliation_orchestrator,
    link_alike_orchestrator,
    link_invoices_orchestrator,
    remove_link_orchestrator,
    use_filed_dates_orchestrator,
)
from .gstr1_invoice_list import (
    compute_gstr1_invoice_list,
    default_month_first_for_fy,
    fy_month_select_options,
    parse_month_param,
    window_for_fy_month,
)
from .monthly_invoice_summary import compute_monthly_invoice_summary
from .sales_ledger_tb import (
    STATUS_SCOPE_CHOICES,
    compute_sales_ledger_tb,
)
from .narration_build import narration_suggestion_for_udin
from .permissions import require_setup_module as _require_setup_module
from .preview_context import build_invoice_preview_context
from .credit_note_list import credit_note_list_orchestrator, show_credit_notes_on
from .bulk_pdf_zip import save_bulk_invoice_zip
from .pdf_export import PdfExportError, invoice_html_list_to_pdf_bytes
from django.template.loader import render_to_string
from django.http import FileResponse
from .udin_map_sync import sync_udin_flags_for_pks

MAP_FORMSET_PREFIX = "maps"


def _invoice_nav_neighbors(inv):
    """Chronological neighbours (same as date-ASC on the grid): Previous = earlier, Next = later."""
    if inv is None:
        return None, None
    qs = Invoice.objects.all()
    earlier = (
        qs.filter(
            Q(invoice_date__lt=inv.invoice_date)
            | Q(invoice_date=inv.invoice_date, id__lt=inv.id)
        )
        .order_by("-invoice_date", "-id")
        .first()
    )
    later = (
        qs.filter(
            Q(invoice_date__gt=inv.invoice_date)
            | Q(invoice_date=inv.invoice_date, id__gt=inv.id)
        )
        .order_by("invoice_date", "id")
        .first()
    )
    return earlier, later


def _udin_choice_meta(qs):
    meta = {}
    for u in qs.select_related("client", "service"):
        meta[str(u.pk)] = {
            "hasTv": u.inv_tv_amount is not None,
            "tv": "" if u.inv_tv_amount is None else str(u.inv_tv_amount),
            "client": u.client.client_short_name,
            "client_id": u.client_id,
            "client_code": u.client.client_code,
            "service": u.service.service_desc,
            "service_code": u.service.service_code,
            "invoice_tax_type": u.client.invoice_tax_type,
            "narration_suggestion": narration_suggestion_for_udin(u),
            "default_line_desc": u.service.service_desc,
            "udin_remarks": (u.service_remarks or u.remarks or "").strip(),
            "ay_fy": (u.ay_fy or "").strip(),
            "inv_date": u.inv_date.isoformat() if u.inv_date else "",
        }
    return meta


def _map_formset_for_request(*, data, instance: Invoice | None):
    invoice_pk = instance.pk if instance else None
    initial = []
    if instance:
        initial = [
            {
                "udin": m.udin_id,
                "service_desc": m.service_desc,
                "line_amount": m.line_amount,
            }
            for m in instance.inv_udin_maps.order_by("line_no")
        ]
    kwargs = {"initial": initial, "prefix": MAP_FORMSET_PREFIX, "invoice_pk": invoice_pk}
    if data is not None:
        return InvUdinMapFormSet(data, **kwargs)
    return InvUdinMapFormSet(**kwargs)


@login_required
def sales_hub(request):
    _require_setup_module(request)
    return render(request, "invoices/sales_hub.html")


@login_required
def reports_home(request):
    _require_setup_module(request)
    return render(request, "invoices/reports.html")


def _fiscal_year_containing_date(d: date) -> FiscalYear | None:
    """Prefer master dates; fall back to FY label from Indian April–March calendar."""
    fy = (
        FiscalYear.objects.filter(start_date__lte=d, end_date__gte=d)
        .order_by("-fy_no")
        .first()
    )
    if fy is not None:
        return fy
    label = fy_no_from_calendar_date(d)
    return FiscalYear.objects.filter(fy_no__iexact=label).first()


@login_required
def reports_sales_ledger_tb(request):
    _require_setup_module(request)
    today = timezone.localdate()
    current_fy = _fiscal_year_containing_date(today)
    fiscal_years = list(FiscalYear.objects.all())

    fy_param = request.GET.get("fy")
    selected_fy = None
    if fy_param and str(fy_param).isdigit():
        selected_fy = FiscalYear.objects.filter(pk=int(fy_param)).first()
    if selected_fy is None:
        selected_fy = current_fy
    if selected_fy is None and fiscal_years:
        selected_fy = fiscal_years[0]

    submitted = request.GET.get("fy") is not None

    status_filter = (request.GET.get("status") or "all").strip().lower()
    if status_filter not in STATUS_SCOPE_CHOICES:
        status_filter = "all"

    tb = None
    if submitted and selected_fy is not None:
        tb = compute_sales_ledger_tb(selected_fy, invoice_status=status_filter)

    return render(
        request,
        "invoices/reports_sales_ledger_tb.html",
        {
            "fiscal_years": fiscal_years,
            "current_fy": current_fy,
            "selected_fy": selected_fy,
            "report_submitted": submitted,
            "status_filter": status_filter,
            "tb": tb,
        },
    )


@login_required
def reports_monthly_summary(request):
    _require_setup_module(request)
    today = timezone.localdate()
    current_fy = _fiscal_year_containing_date(today)
    fiscal_years = list(FiscalYear.objects.all())

    fy_param = request.GET.get("fy")
    selected_fy = None
    if fy_param and str(fy_param).isdigit():
        selected_fy = FiscalYear.objects.filter(pk=int(fy_param)).first()
    if selected_fy is None:
        selected_fy = current_fy
    if selected_fy is None and fiscal_years:
        selected_fy = fiscal_years[0]

    submitted = request.GET.get("fy") is not None

    status_filter = (request.GET.get("status") or "all").strip().lower()
    if status_filter not in STATUS_SCOPE_CHOICES:
        status_filter = "all"

    month_rows = None
    total_row = None
    if submitted and selected_fy is not None:
        month_rows, total_row = compute_monthly_invoice_summary(
            selected_fy,
            invoice_status=status_filter,
        )

    return render(
        request,
        "invoices/reports_monthly_summary.html",
        {
            "fiscal_years": fiscal_years,
            "current_fy": current_fy,
            "selected_fy": selected_fy,
            "report_submitted": submitted,
            "status_filter": status_filter,
            "month_rows": month_rows,
            "total_row": total_row,
        },
    )


@login_required
def reports_gstr1_invoice_list(request):
    _require_setup_module(request)
    today = timezone.localdate()
    current_fy = _fiscal_year_containing_date(today)
    fiscal_years = list(FiscalYear.objects.all())

    fy_param = request.GET.get("fy")
    selected_fy = None
    if fy_param and str(fy_param).isdigit():
        selected_fy = FiscalYear.objects.filter(pk=int(fy_param)).first()
    if selected_fy is None:
        selected_fy = current_fy
    if selected_fy is None and fiscal_years:
        selected_fy = fiscal_years[0]

    submitted = request.GET.get("fy") is not None

    status_filter = (request.GET.get("status") or "all").strip().lower()
    if status_filter not in STATUS_SCOPE_CHOICES:
        status_filter = "all"

    ytd = request.GET.get("ytd") == "on"

    month_options: list[dict[str, str]] = []
    selected_month_value = ""
    if selected_fy:
        month_options = fy_month_select_options(selected_fy)
        parsed = parse_month_param(request.GET.get("month"), selected_fy)
        month_first = parsed if parsed is not None else default_month_first_for_fy(selected_fy, today)
        selected_month_value = month_first.isoformat()[:7]

    report_rows = None
    window = None
    if submitted and selected_fy is not None and selected_month_value:
        mf = parse_month_param(selected_month_value, selected_fy)
        if mf is None:
            mf = default_month_first_for_fy(selected_fy, today)
        window = window_for_fy_month(selected_fy, month_first=mf, ytd=ytd)
        report_rows = compute_gstr1_invoice_list(
            window.date_from,
            window.date_to,
            invoice_status=status_filter,
        )

    export_fmt = (request.GET.get("export") or "").strip().lower()
    if (
        report_rows is not None
        and window is not None
        and selected_fy is not None
        and export_fmt in EXPORT_FORMATS
    ):
        fn = f"gstr1_{selected_fy.fy_no}_{window.date_from}_{window.date_to}_{status_filter}"
        return gstr1_export_http_response(
            report_rows=report_rows,
            export_fmt=export_fmt,
            filename_base=fn,
        )

    return render(
        request,
        "invoices/reports_gstr1_invoice_list.html",
        {
            "fiscal_years": fiscal_years,
            "current_fy": current_fy,
            "selected_fy": selected_fy,
            "report_submitted": submitted,
            "status_filter": status_filter,
            "month_options": month_options,
            "selected_month_value": selected_month_value,
            "ytd": ytd,
            "window": window,
            "report_rows": report_rows,
        },
    )


def _gst_reconciliation_action(request):
    try:
        if request.POST.get("action") == "use_filed_dates":
            count = use_filed_dates_orchestrator({int(pk) for pk in request.POST.getlist("invoice")})
            if count:
                messages.success(request, f"{count} invoices now have the GSTR-1 date.")
            else:
                messages.error(request, "Select at least one invoice.")
        elif request.POST.get("action") == "link_alike":
            filed_pk, invoice_pk = (int(request.POST.get(k) or 0) for k in ("filed", "invoice"))
            messages.success(request, link_alike_orchestrator(filed_pk, invoice_pk, request.user))
        elif request.POST.get("action") == "add_filed":
            service = Service.objects.filter(pk=int(request.POST.get("service") or 0)).first()
            if service is None:
                messages.error(request, "Select the service.")
                return
            inv = add_filed_invoice_orchestrator(int(request.POST.get("filed") or 0), service, request.user)
            messages.success(request, f"{inv.invoice_no} is added to the books as Fresh. Post it from the invoice list.")
    except ValueError as exc:
        messages.error(request, str(exc))
    except InternalError as exc:  # the database refuses a change in a closed FY
        messages.error(request, str(exc).splitlines()[0])
    except IntegrityError:  # another user did the same at the same moment
        messages.error(request, "This was changed just now by another user. Check the list and try again.")


@login_required
def gst_reconciliation(request):
    _require_setup_module(request)
    if request.method == "POST":
        _gst_reconciliation_action(request)
        query = urlencode({"fy": request.POST.get("fy", "")})
        return redirect(f"{reverse('invoice_gst_reconciliation')}?{query}")
    today = timezone.localdate()
    fiscal_years = list(FiscalYear.objects.filter(end_date__gte=GST_START, start_date__lte=today))
    if fiscal_years:  # not saved: only a choice in the list
        fiscal_years.append(FiscalYear(fy_no=ALL_YEARS, start_date=GST_START, end_date=today))
    selected_fy = next((fy for fy in fiscal_years if fy.fy_no == request.GET.get("fy")), None)
    if selected_fy is None and fiscal_years:
        selected_fy = fiscal_years[0]
    reco = None
    if selected_fy:
        try:
            reco = gst_reconciliation_orchestrator(selected_fy)
        except ValueError as exc:
            messages.error(request, str(exc))
    return render(
        request,
        "invoices/gst_reconciliation.html",
        {
            "fiscal_years": fiscal_years,
            "selected_fy": selected_fy,
            "reco": reco,
            "services": Service.objects.all(),
        },
    )


@login_required
def gst_invoice_link(request, filed_pk: int):
    """Record which books invoices make up one GSTR-1 invoice, and why."""
    _require_setup_module(request)
    if request.method == "POST":
        try:
            if request.POST.get("action") == "remove":
                remove_link_orchestrator(int(request.POST.get("link") or 0), request.user)
                messages.success(request, "The link is removed. It stays in the history below.")
            else:
                pks = {int(pk) for pk in request.POST.getlist("invoice")}
                count = link_invoices_orchestrator(filed_pk, pks, request.POST.get("reason", ""), request.user)
                messages.success(request, f"Saved: {count} invoices linked.")
                fy_no = request.GET.get("fy") or filed_invoice_orchestrator(filed_pk)["fy_no"]
                return redirect(f"{reverse('invoice_gst_reconciliation')}?{urlencode({'fy': fy_no})}")
        except ValueError as exc:
            messages.error(request, str(exc))
        except IntegrityError:  # another user linked the same invoice at the same moment
            messages.error(request, "A selected invoice was linked just now by another user.")
        return redirect(request.get_full_path())  # keeps the year chosen on the page before
    filed = filed_invoice_orchestrator(filed_pk)
    if filed is None:
        raise Http404("GSTR-1 invoice not found")
    return render(request, "invoices/gst_invoice_link.html", {**filed, "back_fy": request.GET.get("fy") or filed["fy_no"]})


@login_required
def receipts_home(request):
    _require_setup_module(request)
    return render(request, "invoices/receipts.html")
def _latest_invoice_fy() -> FiscalYear | None:
    latest_inv = Invoice.objects.order_by("-invoice_date", "-id").first()
    if latest_inv is None:
        return None
    return _fiscal_year_containing_date(latest_inv.invoice_date)


# read from the journal entry link, so new and earlier-books invoices without an entry both count as not posted
_INVOICE_LIST_SESSION_KEY = "invoice_list_selection"
INVOICE_LIST_STATUSES = {"all": "All", "not_posted": "Not posted to GL", "posted": "Posted to GL"}


@login_required
def invoice_list(request):
    _require_setup_module(request)
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "delete":
            inv = get_object_or_404(Invoice, pk=request.POST.get("pk"))
            if inv.posted_gl_header_id or inv.status == InvoiceStatus.BOOKS:
                messages.error(
                    request,
                    "This invoice is posted to the general ledger or is from the earlier books, and cannot be deleted.",
                )
                return redirect("invoices")
            udin_pks = set(inv.inv_udin_maps.values_list("udin_id", flat=True))
            inv.delete()
            sync_udin_flags_for_pks(udin_pks)
            return redirect("invoices")
        if action == "refresh_from_udin":
            inv = get_object_or_404(Invoice, pk=request.POST.get("pk"))
            if inv.posted_gl_header_id or inv.status == InvoiceStatus.BOOKS:
                messages.error(request, "This invoice is posted to the general ledger or is from the earlier books, and cannot be refreshed.")
                return redirect("invoices")
            maps = list(
                inv.inv_udin_maps.select_related("udin", "udin__client", "udin__service").order_by("line_no")
            )
            if not maps:
                messages.error(request, "This invoice has no linked UDINs to refresh from.")
                return redirect("invoices")
            if len({m.udin.service_id for m in maps}) > 1:  # a UDIN's service can be edited after it was linked
                messages.error(request, "All UDINs on one invoice must be for the same service. Correct the UDIN first.")
                return redirect("invoices")
            map_rows = []
            for m in maps:
                udin = m.udin
                service_desc = (udin.service_remarks or udin.remarks or m.service_desc or "").strip()
                line_amount = udin.inv_tv_amount if udin.inv_tv_amount is not None else m.line_amount
                map_rows.append((udin, service_desc, money2(line_amount)))
            first_udin = maps[0].udin
            tax_type = first_udin.client.invoice_tax_type
            entries = [{"line_amount": r[2], "service_desc": r[1]} for r in map_rows]
            lines = build_invoice_lines_from_map_entries(map_entries=entries, invoice_tax_type=tax_type)
            tv = money2(sum(r[2] for r in map_rows))
            tax_tot = taxes_total_from_lines(lines)
            gross = gross_from_lines(lines, tv)
            with transaction.atomic():
                inv.client = first_udin.client
                inv.service = first_udin.service
                inv.invoice_date = first_udin.inv_date or inv.invoice_date
                inv.inv_taxable_value = tv
                inv.taxes = tax_tot
                inv.inv_gross = gross
                inv.save()
                persist_maps_and_lines(invoice=inv, map_rows=map_rows, invoice_tax_type=tax_type)
            messages.success(request, f"Invoice {inv.invoice_no} refreshed from UDIN data (Inv No unchanged).")
            return redirect("invoices")
        if action == "bulk_print_pdfs":
            ids = request.POST.getlist("invoice_id")
            invs = list(
                Invoice.objects.filter(pk__in=ids)
                .select_related("client", "service", "fiscal_year", "created_by")
                .prefetch_related(
                    Prefetch(
                        "inv_udin_maps",
                        queryset=InvUdinMap.objects.select_related("udin").order_by("line_no"),
                    )
                )
            )
            if not invs:
                messages.warning(request, "Select at least one invoice to print.")
                return redirect("invoices")
            html_docs = []
            safe_names = []
            for inv in invs:
                ctx = build_invoice_preview_context(request, inv)
                html_docs.append(render_to_string("invoices/invoice_preview.html", ctx, request=request))
                safe_names.append(re.sub(r"[^\w.\-]+", "_", inv.invoice_no) or f"inv_{inv.pk}")
            try:
                pdf_parts = invoice_html_list_to_pdf_bytes(html_documents=html_docs)
            except PdfExportError as exc:
                messages.error(request, f"PDF export failed: {exc}")
                return redirect("invoices")
            rel_path, abs_path = save_bulk_invoice_zip(pdf_parts=pdf_parts, safe_names=safe_names)
            return FileResponse(
                open(abs_path, "rb"),
                as_attachment=True,
                filename=abs_path.name,
                content_type="application/zip",
            )
        if action == "bulk_authorize":
            ids = request.POST.getlist("invoice_id")
            n, errs = bulk_post_fresh_invoices_to_gl(invoice_pks=ids, user=request.user)
            if n:
                messages.success(
                    request,
                    f"Posted {n} invoice(s) to the GL and marked them Authorised.",
                )
            for e in errs:
                messages.error(request, e)
        return redirect("invoices")

    # the last choice is kept in the session, so a reload or coming back shows the same list
    saved = request.session.get(_INVOICE_LIST_SESSION_KEY, {})
    status_filter = (request.GET.get("status") or saved.get("status") or "not_posted").strip().lower()
    if status_filter not in INVOICE_LIST_STATUSES:
        status_filter = "not_posted"

    fiscal_years = list(FiscalYear.objects.all())
    fy_param = request.GET.get("fy") or saved.get("fy")
    if fy_param == "all":
        selected_fy = None
    elif fy_param and str(fy_param).isdigit():
        selected_fy = FiscalYear.objects.filter(pk=int(fy_param)).first()
        if selected_fy is None:
            selected_fy = _latest_invoice_fy() or (fiscal_years[0] if fiscal_years else None)
    else:
        selected_fy = _latest_invoice_fy() or (fiscal_years[0] if fiscal_years else None)
    if "status" in request.GET or "fy" in request.GET:
        request.session[_INVOICE_LIST_SESSION_KEY] = {
            "status": status_filter,
            "fy": str(selected_fy.pk) if selected_fy else "all",
        }

    inv_qs = Invoice.objects.select_related(
        "client", "service", "fiscal_year", "created_by", "posted_gl_header"
    ).prefetch_related(
        Prefetch(
            "inv_udin_maps",
            queryset=InvUdinMap.objects.select_related("udin").order_by("line_no"),
        )
    )
    if status_filter != "all":
        inv_qs = inv_qs.posted_to_gl(status_filter == "posted")
    if selected_fy is not None:
        inv_qs = inv_qs.filter(
            invoice_date__gte=selected_fy.start_date,
            invoice_date__lte=selected_fy.end_date,
        )
    invoices = inv_qs.order_by("-invoice_date", "-id")

    totals = invoices.aggregate(
        total_tv=Sum("inv_taxable_value"),
        total_taxes=Sum("taxes"),
        total_gross=Sum("inv_gross"),
    )

    return render(
        request,
        "invoices/invoices.html",
        {
            "invoices": show_credit_notes_on(invoices),
            "status_filter": status_filter,
            "statuses": INVOICE_LIST_STATUSES.items(),
            "fiscal_years": fiscal_years,
            "selected_fy": selected_fy,
            "totals": totals,
        },
    )



@login_required
def credit_note_list(request):
    _require_setup_module(request)
    if request.method == "POST":
        n, errs = post_credit_notes_to_gl(credit_note_pks=request.POST.getlist("credit_note_id"), user=request.user)
        if n:
            messages.success(request, f"Posted {n} credit note(s) to the GL.")
        for e in errs:
            messages.error(request, e)
        return redirect(request.get_full_path())  # the chosen year stays
    return render(request, "invoices/credit_notes.html", credit_note_list_orchestrator(request.GET.get("fy"), request.GET.get("show")))


@login_required
def unpaid_at_year_end(request):
    """Tick unpaid invoices; Post reverses them on the last day of the year and posts them again on the next day."""
    return _year_end_view(request, YearEndUnpaidInvoicesOrchestrator())


@login_required
def earlier_invoices_received(request):
    """Tick invoices of the earlier books received in the year; Post enters their fees and GST on its last day."""
    return _year_end_view(request, EarlierInvoicesReceivedOrchestrator())


def _year_end_view(request, orchestrator):
    _require_setup_module(request)
    if request.method == "POST":
        fy = get_object_or_404(FiscalYear, pk=request.POST.get("fy"), end_date__lt=timezone.localdate())
        pks = request.POST.getlist("invoice")
        try:
            if request.POST.get("action") == "remove":
                messages.success(request, f"Entries of {orchestrator.remove(fy=fy, invoice_pks=pks)} invoices removed.")
            else:
                count, amount = orchestrator.post(fy=fy, invoice_pks=pks, user=request.user)
                messages.success(request, f"Entries of {count} invoices posted, {indian_amount(amount)}.")
        except ValidationError as e:
            messages.error(request, "Nothing was saved. " + " ".join(e.messages))
        except InternalError as e:  # the database refuses changes in a closed year
            messages.error(request, f"Nothing was saved. {e}")
        return redirect(request.get_full_path())
    try:
        context = orchestrator.screen(fy_param=request.GET.get("fy"), show=request.GET.get("show"))
    except ValidationError as e:  # an invoice whose lines do not add up, or accounts not set
        messages.error(request, " ".join(e.messages))
        return redirect("sales_hub")
    return render(request, "invoices/year_end_invoices.html", context)


@login_required
def invoice_create(request):
    _require_setup_module(request)
    return _invoice_form_view(request)


@login_required
def invoice_edit(request, pk: int):
    _require_setup_module(request)
    inv = get_object_or_404(Invoice, pk=pk)
    return _invoice_form_view(request, instance=inv)


def _invoice_form_view(request, instance=None):
    invoice_pk = instance.pk if instance else None
    udin_qs = udin_choice_queryset_for_invoice(invoice_pk=invoice_pk)
    udin_choice_meta = _udin_choice_meta(udin_qs)

    if request.method == "POST" and instance is not None and instance.status == InvoiceStatus.BOOKS:
        messages.error(request, "This invoice is from the earlier books and cannot be changed.")
        return redirect("invoice_preview", pk=instance.pk)
    if request.method == "POST":
        form = InvoiceForm(request.POST, instance=instance)
        formset = _map_formset_for_request(data=request.POST, instance=instance)
        if form.is_valid() and formset.is_valid():
            rows = formset._cleaned_map_rows
            duplicate_no = Invoice.objects.filter(
                invoice_no=form.cleaned_data["invoice_no"],
            )
            if instance is not None:
                duplicate_no = duplicate_no.exclude(pk=instance.pk)
            if duplicate_no.exists():
                form.add_error(
                    "invoice_no",
                    f"Invoice no {form.cleaned_data['invoice_no']} already exists.",
                )
        if form.is_valid() and formset.is_valid():
            rows = formset._cleaned_map_rows
            tax_type = rows[0][0].client.invoice_tax_type
            entries = [{"line_amount": r[2], "service_desc": r[1]} for r in rows]
            lines = build_invoice_lines_from_map_entries(
                map_entries=entries,
                invoice_tax_type=tax_type,
            )
            tv = money2(sum(r[2] for r in rows))
            tax_tot = taxes_total_from_lines(lines)
            gross = gross_from_lines(lines, tv)
            old_udin_pks = set()
            if instance:
                old_udin_pks = set(instance.inv_udin_maps.values_list("udin_id", flat=True))
            with transaction.atomic():
                inv = form.save(commit=False)
                first_udin = rows[0][0]
                inv.client = first_udin.client
                inv.service = first_udin.service
                inv.inv_taxable_value = tv
                inv.taxes = tax_tot
                inv.inv_gross = gross
                if instance is None:
                    inv.created_by = request.user
                inv.save()
                persist_maps_and_lines(invoice=inv, map_rows=rows, invoice_tax_type=tax_type)
            new_udin_pks = {r[0].pk for r in rows}
            sync_udin_flags_for_pks(old_udin_pks | new_udin_pks, invoice=inv)
            if getattr(formset, "_duplicate_udin", False):
                messages.warning(
                    request,
                    "The same UDIN appears more than once on this invoice. Confirm that is intentional.",
                )
            return redirect("invoice_preview", pk=inv.pk)
        prev_nav, next_nav = _invoice_nav_neighbors(instance)
        return render(
            request,
            "invoices/invoice_form.html",
            {
                "form": form,
                "map_formset": formset,
                "invoice": instance,
                "udin_choice_meta": udin_choice_meta,
                "is_invoice_create": instance is None,
                "invoice_nav_prev": prev_nav,
                "invoice_nav_next": next_nav,
            },
        )

    form = InvoiceForm(instance=instance)
    formset = _map_formset_for_request(data=None, instance=instance)
    prev_nav, next_nav = _invoice_nav_neighbors(instance)
    return render(
        request,
        "invoices/invoice_form.html",
        {
            "form": form,
            "map_formset": formset,
            "invoice": instance,
            "udin_choice_meta": udin_choice_meta,
            "is_invoice_create": instance is None,
            "invoice_nav_prev": prev_nav,
            "invoice_nav_next": next_nav,
        },
    )


@login_required
@require_GET
def invoice_preview(request, pk: int):
    _require_setup_module(request)
    inv = get_object_or_404(
        Invoice.objects.select_related("client", "service", "fiscal_year", "created_by")
        .prefetch_related(
            Prefetch(
                "inv_udin_maps",
                queryset=InvUdinMap.objects.select_related("udin").order_by("line_no"),
            )
        ),
        pk=pk,
    )
    return render(
        request,
        "invoices/invoice_preview.html",
        build_invoice_preview_context(request, inv),
    )


@login_required
@require_GET
def invoice_next_no(request):
    _require_setup_module(request)
    raw_cid = (request.GET.get("client_id") or "").strip()
    raw_date = (request.GET.get("invoice_date") or "").strip()
    if not raw_cid.isdigit() or not raw_date:
        return JsonResponse({"invoice_no": ""}, status=400)
    try:
        inv_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
    except ValueError:
        return JsonResponse({"invoice_no": ""}, status=400)
    client = Client.objects.filter(pk=int(raw_cid)).first()
    if not client:
        return JsonResponse({"invoice_no": ""}, status=404)
    suggested = next_invoice_no(client=client, invoice_date=inv_date)
    return JsonResponse({"invoice_no": suggested})

