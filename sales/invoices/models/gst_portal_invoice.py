from django.db import models


class GstPortalInvoiceQuerySet(models.QuerySet):
    def filed(self):
        """Rows as filed; an invoice amended later is taken only at its amended value."""
        amended = self.filter(doc_type="B2BA").values("orig_inv_no")
        return self.exclude(doc_type="B2B", inv_no__in=amended)


class GstPortalInvoice(models.Model):
    """GSTR-1 rows downloaded from the GST portal. B2CS is one total a period, without invoice numbers."""

    period = models.CharField(max_length=6)  # MMYYYY
    doc_type = models.CharField(max_length=10)
    ctin = models.CharField(max_length=15)
    inv_no = models.CharField(max_length=50)
    inv_date = models.DateField(null=True)
    orig_inv_no = models.CharField(max_length=50)
    rate = models.DecimalField(max_digits=5, decimal_places=2, null=True)
    taxable = models.DecimalField(max_digits=14, decimal_places=2)
    igst = models.DecimalField(max_digits=14, decimal_places=2)
    cgst = models.DecimalField(max_digits=14, decimal_places=2)
    sgst = models.DecimalField(max_digits=14, decimal_places=2)

    objects = GstPortalInvoiceQuerySet.as_manager()

    def tax_rows(self):
        """CGST and SGST, or IGST, as filed; in the shape InvoiceServiceLine.replace takes."""
        half = self.rate / 2
        taxes = [("CGST", half, self.cgst), ("SGST", half, self.sgst), ("IGST", self.rate, self.igst)]
        return [{"line_type": t, "percentage": rate, "item_amount": amount} for t, rate, amount in taxes if amount]

    class Meta:
        db_table = "gst_invoices_portal"
        managed = False  # loaded from the portal files, never changed here
