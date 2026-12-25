from datetime import date

from django.conf import settings
from django.db import models

from gl.fiscal_years.fy_calendar import fy_no_from_calendar_date
from gl.fiscal_years.models import FiscalYear
from sales.clients.models import Client
from sales.services.models import Service

from .invoice_status import InvoiceStatus


GL_FROM = date(2025, 4, 1)  # FY26: no back posting of invoices from the earlier books


class InvoiceQuerySet(models.QuerySet):
    def posted_to_gl(self, posted):
        return self.filter(posted_gl_header__isnull=not posted)

    def in_gl_up_to(self, day):
        """Posted to GL and dated on or before ``day``."""
        return self.posted_to_gl(True).filter(invoice_date__lte=day)

    def earlier_books(self):
        """Dated before the ledger took invoices; their fees are posted when received."""
        return self.posted_to_gl(False).filter(invoice_date__lt=GL_FROM)

    def use_filed_date(self, pk, filed_date):
        """Take the invoice date filed in GSTR-1. A later books date was the day it was released, so it is kept as that."""
        inv = self.select_for_update().get(pk=pk)
        if inv.release_date is None and inv.invoice_date > filed_date:
            inv.release_date = inv.invoice_date
        inv.invoice_date = filed_date
        inv.inv_fy = fy_no_from_calendar_date(filed_date)
        inv.save(update_fields=["invoice_date", "inv_fy", "release_date", "updated_on"])
        return inv

    def add_filed(self, row, client, service, user):
        """Add an invoice exactly as filed in GSTR-1 (a GstPortalInvoice). It is Fresh: not in the ledger until posted."""
        taxes = sum(t["item_amount"] for t in row.tax_rows())
        return self.create(
            client=client,
            invoice_date=row.inv_date,
            invoice_no=row.inv_no,
            service=service,
            fiscal_year=FiscalYear.objects.get(fy_no=fy_no_from_calendar_date(row.inv_date)),
            inv_taxable_value=row.taxable,
            taxes=taxes,
            inv_gross=row.taxable + taxes,
            created_by=user,
        )


class Invoice(models.Model):
    client = models.ForeignKey(
        Client,
        on_delete=models.PROTECT,
        related_name="invoices",
    )
    invoice_date = models.DateField(db_column="inv_date")
    release_date = models.DateField(null=True, blank=True, editable=False)  # the day it was given to the client
    invoice_no = models.CharField(max_length=50, unique=True, db_column="inv_no")
    service = models.ForeignKey(
        Service,
        on_delete=models.PROTECT,
        related_name="invoices",
    )
    fiscal_year = models.ForeignKey(
        FiscalYear,
        on_delete=models.PROTECT,
        related_name="invoices",
        to_field="fy_no",
        db_column="service_fy",  # the year of the work; very old years have no row in financial_years
        null=True,
    )
    # text copies the table keeps beside the links; filled in save()
    service_name = models.CharField(max_length=100, db_column="service", editable=False, default="")
    inv_fy = models.CharField(max_length=10, editable=False, default="")  # the year of the invoice date
    inv_taxable_value = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        help_text="Invoice taxable value (Inv Tv).",
        db_column="inv_tv",
    )
    taxes = models.DecimalField(max_digits=14, decimal_places=2, default=0, db_column="tax")
    inv_gross = models.DecimalField(max_digits=14, decimal_places=2)
    cn_gross = models.DecimalField(max_digits=14, decimal_places=2, default=0, editable=False)  # credit notes; set by a database trigger
    narration = models.TextField(
        db_column="remarks",
        max_length=500,
        blank=True,
        default="",
        help_text="Optional text printed on the invoice (e.g. scope or reference).",
    )
    status = models.CharField(
        max_length=20,
        choices=InvoiceStatus.choices,
        default=InvoiceStatus.FRESH,
        db_index=True,
        help_text="Fresh when created; bulk post from the invoice list creates GL and sets Authorised.",
    )
    posted_gl_header = models.OneToOneField(
        "gl_journal.GlHeader",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="posted_from_invoice",
        help_text="Authorised GL voucher created when this invoice was posted from Sales.",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_invoices",
        null=True,  # rows from the earlier books have no author; a required link would hide them in joins
        editable=False,
    )
    created_on = models.DateTimeField(auto_now_add=True)
    updated_on = models.DateTimeField(auto_now=True)

    objects = InvoiceQuerySet.as_manager()

    class Meta:
        db_table = "invoices"
        ordering = ["-invoice_date", "-id"]

    def save(self, *args, **kwargs):
        if kwargs.get("update_fields") is None:
            self.service_name = self.service.service_desc
            self.inv_fy = fy_no_from_calendar_date(self.invoice_date)
        super().save(*args, **kwargs)

    @property
    def why_not_postable(self):
        """Empty when a journal entry can be made for this invoice."""
        if self.posted_gl_header_id or self.status == InvoiceStatus.AUTHORISED:
            return "already posted to GL"
        if self.status == InvoiceStatus.BOOKS and self.invoice_date < GL_FROM:
            return "from a year before FY26"
        if not self.inv_gross:
            return "zero value"
        return ""

    def __str__(self):
        return f"{self.invoice_no} · {self.client.client_short_name}"
