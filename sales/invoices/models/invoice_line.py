from decimal import ROUND_HALF_UP, Decimal

from django.db import models

from sales.services.models import Service

from .invoice import Invoice


class InvoiceLine(models.Model):
    """One display line on an invoice (a service, or a tax total). Read only: a view over the two tables below."""

    invoice = models.ForeignKey(Invoice, on_delete=models.DO_NOTHING, related_name="invoice_lines")
    line_no = models.PositiveSmallIntegerField()
    line_type = models.CharField(max_length=16)
    line_base_amount = models.DecimalField(max_digits=14, decimal_places=2)
    percentage = models.DecimalField(max_digits=6, decimal_places=2)
    item_amount = models.DecimalField(max_digits=14, decimal_places=2)
    line_description = models.CharField(max_length=255, blank=True, default="")

    class Meta:
        managed = False
        db_table = "invoice_line_rows"
        ordering = ["invoice_id", "line_no"]

    def __str__(self):
        return f"{self.invoice_id} L{self.line_no} {self.line_type}"


class InvoiceServiceLine(models.Model):
    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="service_lines")
    line_no = models.IntegerField()
    service = models.ForeignKey(Service, on_delete=models.PROTECT, related_name="invoice_lines")
    taxable_value = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        db_table = "invoice_lines"
        ordering = ["invoice_id", "line_no"]
        constraints = [models.UniqueConstraint(fields=["invoice", "line_no"], name="uq_invoice_line_no")]

    @classmethod
    def replace(cls, invoice, rows, service_ids=()):
        """Store display rows (from build_invoice_lines_from_map_entries) as service lines and their taxes.

        service_ids: the service of each service row, in order; None or missing means the invoice's service.
        Each tax total is shared over the service lines by taxable value; the last line takes the rounding.
        """
        cls.objects.filter(invoice=invoice).delete()
        services = [r for r in rows if r["line_type"] == "Service"]
        total = sum((r["item_amount"] for r in services), Decimal("0"))
        lines = []
        for n, row in enumerate(services):
            service_id = service_ids[n] if n < len(service_ids) and service_ids[n] else invoice.service_id
            lines.append(cls.objects.create(invoice=invoice, line_no=n + 1, service_id=service_id,
                                            taxable_value=row["item_amount"]))
        for tax in rows:
            if tax["line_type"] == "Service" or not lines:
                continue
            left = tax["item_amount"]
            for line in lines:
                share = left if line is lines[-1] else (
                    tax["item_amount"] * line.taxable_value / total if total else Decimal("0")
                ).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
                left -= share
                InvoiceTaxLine.objects.create(invoice_line=line, tax_component=tax["line_type"],
                                              base_amount=line.taxable_value, rate=tax["percentage"], amount=share)


class InvoiceTaxLine(models.Model):
    invoice_line = models.ForeignKey(InvoiceServiceLine, on_delete=models.CASCADE, related_name="tax_lines")
    tax_component = models.CharField(max_length=4)
    base_amount = models.DecimalField(max_digits=14, decimal_places=2)
    rate = models.DecimalField(max_digits=6, decimal_places=3)
    amount = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        db_table = "invoice_tax_lines"
        constraints = [models.UniqueConstraint(fields=["invoice_line", "tax_component"], name="uq_invoice_tax_component")]
