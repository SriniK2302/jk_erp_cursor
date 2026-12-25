from calendar import monthrange
from pathlib import Path

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import InternalError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from .forms import BankPostingRuleForm, BankTransactionSourceObForm, FbForm, SourceBankCashAcForm
from .models import (
    BankPostingRule,
    BankStatementUpload,
    BankTransactionSource,
    BankTransactionSourceOb,
    BankTransactionSourceSummary,
    Fb,
    SourceBankCashAc,
)

from .services.build_month_summary import build_month_summary
from .services.build_ym import build_ym
from .services.extract_closing_balance import (
    extract_closing_balance,
    extract_closing_balances_for_months,
)
from .services.summary_report import build_summary_report, calendar_months_in_fiscal_year
from .services.import_into_bank_transactions_source import orchestrate_import_preview, commit_dataset_to_postgres
from .services.journal_posting import (
    FIRST_DATE,
    STEPS,
    BankJournalPostingOrchestrator,
    entries_for,
    is_receipt,
    receipts_for,
    steps_of,
    takes_client,
)
from .services.import_statement_file import orchestrate_statement_preview
from .services.receipt_matching import ReceiptMatchOrchestrator
from .services.tds_posting import TdsPostingOrchestrator
from .templatetags.indian_numbers import indian_amount


@login_required
def bank_transactions_summary_report(request):
    from django.utils import timezone

    from gl.fiscal_years.models import FiscalYear

    today = timezone.localdate()
    fiscal_years = list(FiscalYear.objects.all().order_by("fy_no"))
    current_fy = None
    for fy in fiscal_years:
        if fy.start_date <= today <= fy.end_date:
            current_fy = fy
            break

    if request.method == "POST":
        row = get_object_or_404(BankTransactionSourceSummary, pk=request.POST.get("pk"))
        raw = (request.POST.get("cb_from_statement") or "").strip()
        anchor = request.POST.get("anchor", "")
        redirect_url = f"{request.path}?fy={request.POST.get('fy', '')}" + (f"#{anchor}" if anchor else "")
        if raw == "":
            row.cb_from_statement = None
        else:
            try:
                row.cb_from_statement = float(raw)
            except ValueError:
                messages.error(request, "Statement CB must be a number.")
                return redirect(redirect_url)
        row.save(update_fields=["cb_from_statement"])
        messages.success(request, f"Saved statement CB for {row.source_ac_id} {row.ym}.")
        return redirect(redirect_url)

    fy_param = request.GET.get("fy")
    selected_fy = None
    if fy_param and str(fy_param).isdigit():
        selected_fy = FiscalYear.objects.filter(pk=int(fy_param)).first()
    if selected_fy is None:
        latest_value_date = (
            BankTransactionSource.objects.order_by("-value_date")
            .values_list("value_date", flat=True)
            .first()
        )
        if latest_value_date is not None:
            for fy in sorted(fiscal_years, key=lambda f: f.fy_no, reverse=True):
                if fy.start_date <= latest_value_date <= fy.end_date:
                    selected_fy = fy
                    break
    if selected_fy is None:
        selected_fy = current_fy
    if selected_fy is None and fiscal_years:
        selected_fy = fiscal_years[0]


    source_ac_param = (request.GET.get("source_ac") or "").strip()
    selected_account = source_ac_param or None

    report_rows = []
    if selected_fy is not None:
        report_rows = build_summary_report(
            selected_fy,
            SourceBankCashAc=SourceBankCashAc,
            BankTransactionSourceSummary=BankTransactionSourceSummary,
            BankTransactionSourceOb=BankTransactionSourceOb,
        )

        if selected_account:
            report_rows = [r for r in report_rows if r.source_ac == selected_account]

        latest_uploads = {}
        for upload in BankStatementUpload.objects.filter(fiscal_year=selected_fy).order_by("source_ac_id", "-uploaded_on"):
            if upload.source_ac_id not in latest_uploads:
                latest_uploads[upload.source_ac_id] = upload
        for account in report_rows:
            upload = latest_uploads.get(account.source_ac)
            account.statement_file_url = upload.statement_file.url if upload else None
            account.statement_file_name = upload.statement_file.name.rsplit("/", 1)[-1] if upload else None

        return render(
            request,
            "bank_transactions/bank_transactions_summary_report.html",
            {
                "fiscal_years": fiscal_years,
                "current_fy": current_fy,
                "selected_fy": selected_fy,
                "report_rows": report_rows,
                "all_accounts": SourceBankCashAc.objects.all(),
                "selected_account": selected_account,
            },
        )

@login_required
def bank_transactions_ledger_report(request):
    from gl.fiscal_years.models import FiscalYear

    fiscal_years = list(FiscalYear.objects.all().order_by("fy_no"))

    fy_param = request.GET.get("fy")
    selected_fy = None
    if fy_param and str(fy_param).isdigit():
        selected_fy = FiscalYear.objects.filter(pk=int(fy_param)).first()
    if selected_fy is None and fiscal_years:
        selected_fy = fiscal_years[0]
    all_accounts = list(SourceBankCashAc.for_fy(selected_fy)) if selected_fy else []

    source_ac_param = (request.GET.get("source_ac") or "").strip()
    selected_account = None
    if source_ac_param:
        selected_account = next(
            (a for a in all_accounts if a.source_ac == source_ac_param), None
        )
    if selected_account is None and all_accounts:
        selected_account = all_accounts[0]

    transactions = []
    opening_balance_row = None
    total_debit = 0.0
    total_credit = 0.0

    if selected_fy is not None and selected_account is not None:
        transactions = list(
            BankTransactionSource.objects.filter(
                source_ac=selected_account,
                tran_date__gte=selected_fy.start_date,
                tran_date__lte=selected_fy.end_date,
            ).order_by("tran_date", "tran_id", "pk")
        )
        for txn in transactions:
            total_debit += txn.debit or 0.0
            total_credit += txn.credit or 0.0

        ob_months = {m["ym"] for m in calendar_months_in_fiscal_year(selected_fy)}
        ob_row = BankTransactionSourceOb.objects.filter(source_ac=selected_account).first()
        if ob_row is not None and ob_row.ym in ob_months:
            opening_balance_row = ob_row

    return render(
        request,
        "bank_transactions/bank_transactions_ledger_report.html",
        {
            "fiscal_years": fiscal_years,
            "selected_fy": selected_fy,
            "all_accounts": all_accounts,
            "selected_account": selected_account,
            "transactions": transactions,
            "opening_balance_row": opening_balance_row,
            "total_debit": total_debit,
            "total_credit": total_credit,
        },
    )


@login_required
def bank_transactions_summary_upload_statement(request):
    from urllib.parse import urlencode

    if request.method != "POST":
        return redirect("bank_transactions_summary_report")

    row = get_object_or_404(BankTransactionSourceSummary, pk=request.POST.get("pk"))
    fy_pk = request.POST.get("fy", "")
    anchor = request.POST.get("anchor", "")
    back_url = f"{reverse('bank_transactions_summary_report')}?{urlencode({'fy': fy_pk})}" + (f"#{anchor}" if anchor else "")
    uploaded = request.FILES.get("statement_pdf")

    if uploaded is None:
        messages.error(request, "Choose a PDF file first.")
        return redirect(back_url)

    if not uploaded.name.lower().endswith(".pdf"):
        messages.error(request, "Statement must be a PDF file.")
        return redirect(back_url)

    try:
        amount = extract_closing_balance(uploaded, ym=row.ym)
    except Exception:
        amount = None
        messages.error(
            request,
            f"Could not read {uploaded.name}. It may be a scanned/image PDF. "
            "The file is still saved.",
        )

    fiscal_year = get_object_or_404_fiscal_year(fy_pk)

    # extract_closing_balance() reads the stream to the end; rewind before
    # handing it to the FileField, or the saved copy would come out empty.
    uploaded.seek(0)
    upload = BankStatementUpload.objects.create(
        source_ac=row.source_ac,
        fiscal_year=fiscal_year,
        statement_file=uploaded,
        uploaded_by=request.user if request.user.is_authenticated else None,
    )
    row.statement_upload = upload

    if amount is None:
        row.save(update_fields=["statement_upload"])
        messages.warning(
            request,
            f"Could not find a closing balance in {uploaded.name} for "
            f"{row.source_ac_id} {row.ym}. File saved; enter the amount manually.",
        )
        return redirect(back_url)

    row.cb_from_statement = amount
    row.save(update_fields=["cb_from_statement", "statement_upload"])
    messages.success(
        request,
        f"Auto-filled statement CB {amount:,.2f} for {row.source_ac_id} {row.ym} from {uploaded.name}.",
    )
    return redirect(back_url)


@login_required
def bank_transactions_summary_upload_annual_statement(request):
    from urllib.parse import urlencode

    if request.method != "POST":
        return redirect("bank_transactions_summary_report")

    fy_pk = request.POST.get("fy", "")
    anchor = request.POST.get("anchor", "")
    back_url = f"{reverse('bank_transactions_summary_report')}?{urlencode({'fy': fy_pk})}" + (f"#{anchor}" if anchor else "")

    fiscal_year = get_object_or_404_fiscal_year(fy_pk)
    if fiscal_year is None:
        messages.error(request, "Choose a financial year first.")
        return redirect(back_url)

    account = SourceBankCashAc.objects.filter(source_ac=request.POST.get("source_ac")).first()
    if account is None:
        messages.error(request, "Choose an account first.")
        return redirect(back_url)

    uploaded = request.FILES.get("statement_pdf")
    if uploaded is None:
        messages.error(request, "Choose a PDF file first.")
        return redirect(back_url)

    if not uploaded.name.lower().endswith(".pdf"):
        messages.error(request, "Statement must be a PDF file.")
        return redirect(back_url)

    months = calendar_months_in_fiscal_year(fiscal_year)
    yms = [m["ym"] for m in months]

    try:
        balances_by_ym = extract_closing_balances_for_months(uploaded, yms)
    except Exception:
        messages.error(
            request,
            f"Could not read {uploaded.name}. It may be a scanned/image PDF.",
        )
        return redirect(back_url)

    uploaded.seek(0)
    upload = BankStatementUpload.objects.create(
        source_ac=account,
        fiscal_year=fiscal_year,
        statement_file=uploaded,
        uploaded_by=request.user if request.user.is_authenticated else None,
    )

    rows = BankTransactionSourceSummary.objects.filter(source_ac=account, ym__in=yms)
    rows_by_ym = {row.ym: row for row in rows}

    filled = []
    missing_row = []
    not_found = []
    for ym in yms:
        row = rows_by_ym.get(ym)
        if row is None:
            missing_row.append(ym)
            continue
        amount = balances_by_ym.get(ym)
        if amount is None:
            not_found.append(ym)
            row.statement_upload = upload
            row.save(update_fields=["statement_upload"])
            continue
        row.cb_from_statement = amount
        row.statement_upload = upload
        row.save(update_fields=["cb_from_statement", "statement_upload"])
        filled.append(ym)

    if filled:
        messages.success(
            request,
            f"Auto-filled statement CB for {len(filled)} month(s) of "
            f"{account.source_ac} from {uploaded.name}: {', '.join(filled)}.",
        )
    if not_found:
        messages.warning(
            request,
            "Could not find a closing balance for: " + ", ".join(not_found)
            + ". File is saved against these rows; enter the amount manually.",
        )
    if missing_row:
        messages.warning(
            request,
            "No summary row yet (run Build Month Summary first) for: "
            + ", ".join(missing_row),
        )
    if not filled and not not_found and not missing_row:
        messages.warning(request, f"Nothing to update for {account.source_ac} in this financial year.")

    return redirect(back_url)


def get_object_or_404_fiscal_year(fy_pk):
    from gl.fiscal_years.models import FiscalYear

    if fy_pk and str(fy_pk).isdigit():
        return FiscalYear.objects.filter(pk=int(fy_pk)).first()
    return None


@login_required
def bank_transactions_summary_update_cb(request):
    from urllib.parse import urlencode

    if request.method != "POST":
        return redirect("bank_transactions_summary_report")

    fy_pk = request.POST.get("fy", "")
    anchor = request.POST.get("anchor", "")
    back_url = f"{reverse('bank_transactions_summary_report')}?{urlencode({'fy': fy_pk})}" + (f"#{anchor}" if anchor else "")

    row = get_object_or_404(BankTransactionSourceSummary, pk=request.POST.get("pk"))
    row.cb_from_statement = round(row.cb, 2)
    row.save(update_fields=["cb_from_statement"])
    messages.success(
        request,
        f"Statement CB set to {row.cb_from_statement:,.2f} for {row.source_ac_id} {row.ym}.",
    )
    return redirect(back_url)


@login_required
def bank_transactions_summary_update_cb_annual(request):
    from urllib.parse import urlencode

    if request.method != "POST":
        return redirect("bank_transactions_summary_report")

    fy_pk = request.POST.get("fy", "")
    anchor = request.POST.get("anchor", "")
    back_url = f"{reverse('bank_transactions_summary_report')}?{urlencode({'fy': fy_pk})}" + (f"#{anchor}" if anchor else "")

    fiscal_year = get_object_or_404_fiscal_year(fy_pk)
    if fiscal_year is None:
        messages.error(request, "Choose a financial year first.")
        return redirect(back_url)

    account = SourceBankCashAc.objects.filter(source_ac=request.POST.get("source_ac")).first()
    if account is None:
        messages.error(request, "Choose an account first.")
        return redirect(back_url)

    months = calendar_months_in_fiscal_year(fiscal_year)
    yms = [m["ym"] for m in months]

    rows = BankTransactionSourceSummary.objects.filter(source_ac=account, ym__in=yms)
    updated = 0
    for row in rows:
        row.cb_from_statement = round(row.cb, 2)
        row.save(update_fields=["cb_from_statement"])
        updated += 1

    if updated:
        messages.success(
            request,
            f"Statement CB set to CB for {updated} month(s) of {account.source_ac} in {fiscal_year.fy_no}.",
        )
    else:
        messages.warning(
            request,
            f"No summary rows found for {account.source_ac} in {fiscal_year.fy_no}. "
            "Run Build Month Summary first.",
        )
    return redirect(back_url)


@login_required
def bank_transactions_hub(request):
    return render(request, "bank_transactions/bank_transactions_hub.html", {})


@login_required
def bank_transactions_build_month_summary(request):
    if request.method == "POST":
        report = build_month_summary(
            SourceBankCashAc=SourceBankCashAc,
            BankTransactionSource=BankTransactionSource,
            BankTransactionSourceSummary=BankTransactionSourceSummary,
            BankTransactionSourceOb=BankTransactionSourceOb,
        )
        messages.success(
            request,
            f"Build complete. {report.accounts_processed} account(s) processed, "
            f"{report.months_created} month(s) created, {report.months_updated} month(s) refreshed.",
        )
        if report.accounts_needing_ob:
            messages.warning(
                request,
                "Accounts with no opening balance and no transactions (skipped): "
                + ", ".join(report.accounts_needing_ob),
            )
        if report.accounts_built_without_ob:
            messages.warning(
                request,
                "Built with OB treated as 0 (no opening balance entered yet): "
                + ", ".join(report.accounts_built_without_ob)
                + ". Add the opening balance and run Build Month Summary again to correct it.",
            )
        if report.accounts_with_invalid_ym_transactions:
            messages.warning(
                request,
                "Accounts with transactions missing a valid YM (those transactions were skipped): "
                + ", ".join(report.accounts_with_invalid_ym_transactions),
            )
        if report.accounts_summary_cleaned:
            messages.warning(
                request,
                "Data integrity: removed stale summary rows for account(s) with no "
                "opening balance and no transactions: "
                + ", ".join(report.accounts_summary_cleaned),
            )
        return redirect("bank_transactions_build_month_summary")


    return render(request, "bank_transactions/bank_transactions_build_month_summary.html", {})


@login_required
def bank_transactions_build_ym(request):
    if request.method == "POST":
        force = request.POST.get("force") == "1"
        report = build_ym(BankTransactionSource=BankTransactionSource, force=force)
        if force:
            if report.updated_count == 0:
                messages.success(
                    request,
                    f"All {report.scanned_count} transaction(s) already had the correct "
                    f"YM for their Value Date. Nothing to update.",
                )
            else:
                messages.success(
                    request,
                    f"Recalculate complete. {report.updated_count} of {report.scanned_count} "
                    f"transaction(s) had their YM changed to match Value Date.",
                )
        else:
            if report.updated_count == 0:
                messages.success(
                    request,
                    "All transactions already had a YM. Nothing to fill in.",
                )
            else:
                messages.success(
                    request,
                    f"Build complete. {report.updated_count} transaction(s) had their YM filled in "
                    f"(rows with an existing YM were left untouched).",
                )
                return redirect("bank_transactions_build_ym")

    return render(request, "bank_transactions/bank_transactions_build_ym.html", {})

@login_required
def bank_transactions_fbs(request):
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "delete":
            fb = get_object_or_404(Fb, pk=request.POST.get("pk"))
            fb.delete()
            return redirect("bank_transactions_fbs")
        return redirect("bank_transactions_fbs")

    return render(
        request,
        "bank_transactions/bank_transactions_fbs.html",
        {"fbs": Fb.objects.all()},
    )


def _bank_transactions_fb_form_view(request, instance=None):
    if request.method == "POST":
        form = FbForm(request.POST, instance=instance)
        if form.is_valid():
            form.save()
            return redirect("bank_transactions_fbs")
    else:
        form = FbForm(instance=instance)

    return render(
        request,
        "bank_transactions/bank_transactions_fb_form.html",
        {"form": form, "fb": instance},
    )


@login_required
def bank_transactions_fb_create(request):
    return _bank_transactions_fb_form_view(request)


@login_required
def bank_transactions_fb_edit(request, pk):
    fb = get_object_or_404(Fb, pk=pk)
    return _bank_transactions_fb_form_view(request, instance=fb)


@login_required
def bank_transactions_source_accounts(request):
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "delete":
            ac = get_object_or_404(SourceBankCashAc, pk=request.POST.get("pk"))
            ac.delete()
            return redirect("bank_transactions_source_accounts")
        return redirect("bank_transactions_source_accounts")

    return render(
        request,
        "bank_transactions/bank_transactions_source_accounts.html",
        {"accounts": SourceBankCashAc.objects.all()},
    )


def _bank_transactions_source_account_form_view(request, instance=None):
    if request.method == "POST":
        form = SourceBankCashAcForm(request.POST, instance=instance)
        if form.is_valid():
            form.save()
            return redirect("bank_transactions_source_accounts")
    else:
        form = SourceBankCashAcForm(instance=instance)

    return render(
        request,
        "bank_transactions/bank_transactions_source_account_form.html",
        {"form": form, "account": instance},
    )


@login_required
def bank_transactions_source_account_create(request):
    return _bank_transactions_source_account_form_view(request)


@login_required
def bank_transactions_source_account_edit(request, pk):
    ac = get_object_or_404(SourceBankCashAc, pk=pk)
    return _bank_transactions_source_account_form_view(request, instance=ac)


@login_required
def bank_transactions_source_ob(request):

    if request.method == "POST":
        action = request.POST.get("action")
        if action == "delete":
            ob = get_object_or_404(BankTransactionSourceOb, pk=request.POST.get("pk"))
            ob.delete()
            return redirect("bank_transactions_source_ob")
        return redirect("bank_transactions_source_ob")

    return render(
        request,
        "bank_transactions/bank_transactions_source_ob.html",
        {
            "obs": BankTransactionSourceOb.objects.select_related("source_ac").all(),
        },
    )


def _bank_transactions_source_ob_form_view(request, instance=None):
    if request.method == "POST":
        form = BankTransactionSourceObForm(request.POST, instance=instance)
        if form.is_valid():
            form.save()
            return redirect("bank_transactions_source_ob")
    else:
        form = BankTransactionSourceObForm(instance=instance)

    return render(
        request,
        "bank_transactions/bank_transactions_source_ob_form.html",
        {
            "form": form,
            "ob": instance,
        },
    )


@login_required
def bank_transactions_source_ob_create(request):
    return _bank_transactions_source_ob_form_view(request)


@login_required
def bank_transactions_source_ob_edit(request, pk):
    ob = get_object_or_404(BankTransactionSourceOb, pk=pk)
    return _bank_transactions_source_ob_form_view(request, instance=ob)



@login_required
def bank_transactions_import(request):
    return render(request, "bank_transactions/bank_transactions_import.html", {
        "excel_path": request.session.get("data_excel_import_path", ""),
        "accounts": SourceBankCashAc.objects.order_by("source_ac"),
    })


@login_required
def bank_transactions_import_choose_file(request):
    from utilities.doc_to_postgres import choose_doc_file

    try:
        path = choose_doc_file()
    except RuntimeError:
        messages.error(request, "Could not open file picker. Run on a machine with desktop access.")
        return redirect("bank_transactions_import")

    if path is None:
        messages.info(request, "File selection cancelled.")
        return redirect("bank_transactions_import")

    request.session["data_excel_import_path"] = str(path.resolve())
    messages.success(request, f"Selected: {path.name}")
    return redirect("bank_transactions_import")

def _import_preview(request, path, sheet_name, context):
    source_ac = (request.POST.get("source_ac") or "").strip()
    if source_ac:
        get_object_or_404(SourceBankCashAc, source_ac=source_ac)
        return orchestrate_statement_preview(path, source_ac)
    return orchestrate_import_preview(path, sheet_name, context)


@login_required
@require_POST
def bank_transactions_import_preview_json(request):
    raw = request.session.get("data_excel_import_path", "") or (
        request.POST.get("excel_path") or ""
    ).strip()
    sheet_name = (request.POST.get("sheet_name") or "").strip()

    if not raw:
        return JsonResponse({"ok": False, "stage": "input", "message": "No file selected."}, status=400)
    path = Path(raw).expanduser()
    if not path.is_file():
        return JsonResponse({"ok": False, "stage": "input", "message": "File not found."}, status=400)

    context = {"file_path": str(path), "sheet_name": sheet_name}

    try:
        result = _import_preview(request, path, sheet_name, context)
    except Exception as exc:
        return JsonResponse({"ok": False, "stage": "orchestrator", "message": f"{type(exc).__name__}: {exc}"},
                            status=400)

    if not result.get("ok"):
        return JsonResponse(result, status=400)
    return JsonResponse(result)


@login_required
@require_POST
def bank_transactions_import_commit_json(request):
    raw = request.session.get("data_excel_import_path", "")
    sheet_name = (request.POST.get("sheet_name") or "").strip()

    if not raw:
        return JsonResponse({"ok": False, "stage": "input", "message": "No file selected."}, status=400)
    path = Path(raw).expanduser()
    if not path.is_file():
        return JsonResponse({"ok": False, "stage": "input", "message": "File not found."}, status=400)

    context = {"file_path": str(path), "sheet_name": sheet_name}

    try:
        preview = _import_preview(request, path, sheet_name, context)
    except Exception as exc:
        return JsonResponse({"ok": False, "stage": "orchestrator", "message": f"{type(exc).__name__}: {exc}"},
                            status=400)

    if not preview.get("ok"):
        return JsonResponse(preview, status=400)

    result = commit_dataset_to_postgres(preview["rows"])
    if not result.get("ok"):
        return JsonResponse({"ok": False, "stage": "commit", "message": result["message"]}, status=400)
    return JsonResponse({"ok": True, "stage": "commit", "message": result["message"], "inserted": result["inserted"]})


def _month_of(fiscal_year, text):
    """First day of the month for "2025-04"; None when it is blank or not in this year."""
    months = calendar_months_in_fiscal_year(fiscal_year) if fiscal_year else []
    return next((m["period_from"] for m in months if f"{m['period_from']:%Y-%m}" == text), None)


def _period(fiscal_year, month):
    """First and last day of the month, or of the whole year when there is no month."""
    if month is None:
        return {"start": fiscal_year.start_date, "end": fiscal_year.end_date}
    return {"start": month, "end": month.replace(day=monthrange(month.year, month.month)[1])}


@login_required
def bank_transactions_post_journal_entries(request):
    """Choose the account of each bank line, post it to journal entries, and edit the posted ones."""
    from django.core.paginator import Paginator

    from config.models import ChartOfAccount, SalesLedgerSettings
    from gl.fiscal_years.models import FiscalYear
    from sales.clients.models import Client

    typed = {}
    typed_clients = {}
    if request.method == "POST":
        pks = [int(pk) for pk in request.POST.getlist("line") if pk.isdigit()]
        orchestrator = BankJournalPostingOrchestrator()
        action = request.POST.get("action")
        try:
            if action == "match":
                contra_pks = [int(pk) for pk in request.POST.getlist("contra") if pk.isdigit()]
                if len(pks) != 1 or len(contra_pks) != 1:
                    raise ValidationError("Tick one transaction and one contra below it, then press Match.")
                messages.success(
                    request, str(orchestrator.match(pk=pks[0], contra_pk=contra_pks[0], user=request.user))
                )
            elif action == "fill":
                if request.GET.get("month") == "all":  # All is for looking; the user fills month by month
                    raise ValidationError("Select one month first; Fill works on one month only.")
                changed, open_lines = orchestrator.fill_accounts(
                    pks=[int(pk) for pk in request.POST.getlist("row") if pk.isdigit()],  # the rows on the screen
                    typed={
                        int(pk): (name, f"cross_{pk}" in request.POST)
                        for key, name in request.POST.items()
                        if key.startswith("account_") and (pk := key.removeprefix("account_")).isdigit()
                    },
                )
                messages.success(
                    request,
                    f"GL accounts filled in {changed} transactions; {open_lines} have no account yet.",
                )
            elif action == "remove":
                messages.success(request, f"{orchestrator.remove(pks=pks)} journal entries removed.")
            else:
                result = orchestrator.post(
                    choices={
                        pk: (request.POST.get(f"account_{pk}", ""), f"cross_{pk}" in request.POST) for pk in pks
                    },
                    user=request.user,
                    clients={pk: request.POST.get(f"client_{pk}", "") for pk in pks},
                )
                messages.success(request, str(result))
            if action != "fill":
                query = request.GET.copy()
                if query.pop("line", None):  # one item was opened from a list: go back to that list
                    query["step"] = query.pop("from", [""])[0]
                return redirect(f"{request.path}?{query.urlencode()}" if query else request.path)
            typed_clients = request.POST  # Fill saves the accounts; clients are saved by Post, so keep them on the screen
        except ValidationError as e:
            typed = typed_clients = request.POST
            messages.error(request, "Nothing was saved. " + " ".join(e.messages))

    fiscal_years = list(FiscalYear.objects.filter(start_date__gte=FIRST_DATE).order_by("fy_no"))
    selected_fy = next((fy for fy in fiscal_years if str(fy.pk) == request.GET.get("fy")), None) or next(
        iter(fiscal_years), None
    )
    accounts = list(SourceBankCashAc.for_fy(selected_fy)) if selected_fy else []
    all_accounts = request.GET.get("source_ac") == "all"
    selected_account = next((a for a in accounts if a.source_ac == request.GET.get("source_ac")), None) or next(
        iter(accounts), None
    )
    all_months = request.GET.get("month") == "all"
    month = _month_of(selected_fy, request.GET.get("month"))
    show = request.GET.get("show", "to_post")
    step = request.GET.get("step") if request.GET.get("step") in STEPS else ""
    control = SalesLedgerSettings.get_solo().sales_ledger_control_account

    only_line = request.GET.get("line") if step == "contra" else None  # opened from "Possible contra" of one line

    rows = []
    to_do = dict.fromkeys(STEPS, 0)
    if selected_account and (month or all_months):  # the user selects the month, or All; nothing is shown before
        lines = BankTransactionSource.objects.filter(
            source_ac__in=accounts if all_accounts else [selected_account],
            tran_date__range=(selected_fy.start_date, selected_fy.end_date),
        ).select_related("source_ac", "contra__source_ac")
        if month:
            lines = lines.filter(tran_date__year=month.year, tran_date__month=month.month)
        lines = list(lines.order_by("tran_date", "pk"))
        entries = entries_for(lines)
        receipts = receipts_for(lines)
        contras = BankJournalPostingOrchestrator().search_contra(lines, entries)
        for line in lines:
            row = {
                "line": line,
                "entries": entries.get(line.pk, {}),
                "client_receipt": receipts.get(line.pk),
                "contras": contras.get(line.pk, []),
            }
            steps = steps_of(
                line, entries=row["entries"], receipt=row["client_receipt"], contras=row["contras"], control=control
            )
            for name, done in steps.items():
                to_do[name] += not done
            row["old_entry"] = bool(row["entries"]) and steps.get("receipts") is False
            row["is_posted"] = line.pk in entries and not row["old_entry"]
            done = steps.get(step) if step else row["is_posted"]
            if only_line:
                if str(line.pk) == only_line and row["contras"]:
                    rows.append(row)
            elif done is not None and (show == "all" or done == (show == "posted")):
                rows.append(row)
    tds_to_do = 0
    if selected_fy and (month or all_months):
        tds_to_do = sum(not row["is_posted"] for row in TdsPostingOrchestrator().rows(**_period(selected_fy, month)))
    page = Paginator(rows, 100).get_page(request.GET.get("page"))
    book = BankPostingRule.book()
    ticked = set(request.POST.getlist("line"))
    old_clients = Client.objects.in_bulk(
        {i.client_id for row in page for e in row["entries"].values() for i in e.lines.all() if i.client_id}
    )
    for row in page:
        line = row["line"]
        row["receipt"] = is_receipt(row["entries"])
        row["ticked"] = str(line.pk) in ticked or str(line.pk) == only_line
        rule = BankPostingRule.find(book, line)
        account, cross = line.gl_account or "", line.is_cross_posted
        if rule and not (account or row["entries"]) and (rule.cross_posting or not cross):
            account, cross = rule.outcome  # shown at once; Fill or Post saves it
        row["rule"] = rule if rule and rule.outcome == (account, cross) else None
        row["account"] = typed.get(f"account_{line.pk}", account)
        if step == "contra" and row["contras"]:  # the reserved account Match posts both sides to
            row["transfer_accounts"] = sorted({contra.posts_to for contra in row["contras"]})
        row["cross"] = f"cross_{line.pk}" in typed if typed else cross
        row["posted"] = [
            (
                book,
                [
                    ("Dr" if i.amount > 0 else "Cr", i.account.account_name)
                    for i in sorted(entry.lines.all(), key=lambda item: -item.amount)
                ],
            )
            for book, entry in row["entries"].items()
        ]
        row["takes_client"] = takes_client(line)
        matched_client = row["client_receipt"].client.client_short_name if row["client_receipt"] else ""
        row["client"] = typed_clients.get(f"client_{line.pk}", matched_client)
        if row["receipt"]:
            other_side = [
                item for item in row["entries"]["JK"].lines.all() if (item.amount > 0) != (line.net_debit > 0)
            ]
            row["account"] = ", ".join(item.account.account_name for item in other_side)
            row["client"] = ", ".join(
                old_clients[item.client_id].client_short_name for item in other_side if item.client_id in old_clients
            )
    keep = request.GET.copy()
    keep.pop("page", None)
    return render(
        request,
        "bank_transactions/bank_transactions_post_journal_entries.html",
        {
            "fiscal_years": fiscal_years,
            "selected_fy": selected_fy,
            "accounts": accounts,
            "source_ac": "all" if all_accounts else selected_account.source_ac if selected_account else "",
            "months": [m["period_from"] for m in calendar_months_in_fiscal_year(selected_fy)] if selected_fy else [],
            "month": "all" if all_months else f"{month:%Y-%m}" if month else "",
            "show": show,
            "step": step,
            "only_line": only_line,
            "from_step": request.GET.get("from", ""),
            "step_tiles": [("", "All lines", None), *((name, label, to_do[name]) for name, label in STEPS.items())],
            "tds_to_do": tds_to_do,
            "show_tiles": [("posted", "Posted"), ("to_post", "To post"), ("all", "All")],
            "page": page,
            "keep": keep.urlencode(),
            "chart": ChartOfAccount.objects.order_by("account_name").values_list("account_name", flat=True),
            "clients": Client.objects.filter(is_active=True)
            .order_by("client_short_name")
            .values_list("client_short_name", flat=True),
            "control_account": control,
        },
    )


@login_required
def bank_transactions_post_tds(request):
    """Tick TDS journals; Post moves their credit to the control account, or posts the difference with the map."""
    from config.models import SalesLedgerSettings
    from gl.fiscal_years.models import FiscalYear

    orchestrator = TdsPostingOrchestrator()
    if request.method == "POST":
        try:
            moved, total = orchestrator.post(
                pks=[int(pk) for pk in request.POST.getlist("entry") if pk.isdigit()], user=request.user
            )
            messages.success(request, f"{moved} TDS entries posted, Cr {indian_amount(total)}.")
        except ValidationError as e:
            messages.error(request, "Nothing was saved. " + " ".join(e.messages))
        except InternalError as e:  # the database refuses changes in a closed year
            messages.error(request, f"Nothing was saved. {e}")
        return redirect(request.get_full_path())

    fiscal_years = list(FiscalYear.objects.filter(start_date__gte=FIRST_DATE).order_by("fy_no"))
    selected_fy = next((fy for fy in fiscal_years if str(fy.pk) == request.GET.get("fy")), None) or next(
        iter(fiscal_years), None
    )
    all_months = request.GET.get("month") == "all"
    month = _month_of(selected_fy, request.GET.get("month"))
    show = request.GET.get("show", "to_post")
    rows = orchestrator.rows(**_period(selected_fy, month)) if selected_fy and (month or all_months) else []
    if show != "all":
        rows = [row for row in rows if row["is_posted"] == (show == "posted")]
    return render(
        request,
        "bank_transactions/bank_transactions_post_tds.html",
        {
            "fiscal_years": fiscal_years,
            "selected_fy": selected_fy,
            "months": [m["period_from"] for m in calendar_months_in_fiscal_year(selected_fy)] if selected_fy else [],
            "month": "all" if all_months else f"{month:%Y-%m}" if month else "",
            "show": show,
            "show_tiles": [("posted", "Posted"), ("to_post", "To post"), ("all", "All")],
            "rows": rows,
            "total": sum(row["credit_amount"] for row in rows),
            "map_total": sum({row["rct_ref"]: row["map_tds"] for row in rows}.values()),
            "control_account": SalesLedgerSettings.get_solo().sales_ledger_control_account,
        },
    )


@login_required
def bank_transactions_match_receipts(request):
    orchestrator = ReceiptMatchOrchestrator()
    if request.method == "POST":
        pks = [int(pk) for pk in request.POST.getlist("line") if pk.isdigit()]
        try:
            if request.POST.get("action") == "unmatch":
                messages.success(request, f"{orchestrator.unmatch(pks=pks)} matches taken off.")
            else:
                n = orchestrator.match(choices={pk: request.POST.get(f"receipt_{pk}", "") for pk in pks})
                messages.success(request, f"{n} bank transactions matched with receipts.")
        except ValidationError as e:
            messages.error(request, "Nothing was saved. " + " ".join(e.messages))
        except InternalError as e:  # the database refuses changes in a closed year
            messages.error(request, f"Nothing was saved. {e}")
        return redirect(request.get_full_path())
    return render(
        request,
        "bank_transactions/bank_transactions_match_receipts.html",
        orchestrator.screen(fy_param=request.GET.get("fy"), show=request.GET.get("show")),
    )


@login_required
def bank_transactions_posting_rules(request):
    if request.method == "POST":
        if request.POST.get("action") == "delete":
            get_object_or_404(BankPostingRule, pk=request.POST.get("pk")).delete()
        return redirect("bank_transactions_posting_rules")
    return render(
        request,
        "bank_transactions/bank_transactions_posting_rules.html",
        {"rules": BankPostingRule.objects.select_related("account")},
    )


def _bank_transactions_posting_rule_form_view(request, instance=None):
    form = BankPostingRuleForm(request.POST or None, instance=instance)
    if request.method == "POST" and form.is_valid():
        form.save()
        return redirect("bank_transactions_posting_rules")
    return render(
        request,
        "bank_transactions/bank_transactions_posting_rule_form.html",
        {"form": form, "rule": instance},
    )


@login_required
def bank_transactions_posting_rule_create(request):
    return _bank_transactions_posting_rule_form_view(request)


@login_required
def bank_transactions_posting_rule_edit(request, pk):
    return _bank_transactions_posting_rule_form_view(request, instance=get_object_or_404(BankPostingRule, pk=pk))
