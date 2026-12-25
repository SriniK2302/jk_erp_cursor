from django.db import models

from .invoice import Invoice
from .receipt import Receipt


class InvRctMapQuerySet(models.QuerySet):
    def copy_invoice_date(self, invoice):
        """The map keeps a copy of the invoice date."""
        return self.filter(invoice=invoice).update(inv_date=invoice.invoice_date)

    def tds_by_receipt(self, receipts):
        """Receipt pk -> the TDS of all its invoices in the map."""
        found = self.filter(receipt__in=receipts).values("receipt").annotate(total=models.Sum("tds"))
        return {row["receipt"]: row["total"] or 0 for row in found}


class InvRctMap(models.Model):
    """Which receipt paid which invoice. Its trigger keeps the amounts received on invoices and receipts."""

    invoice = models.ForeignKey(Invoice, on_delete=models.DO_NOTHING, null=True, related_name="receipt_maps")
    inv_date = models.DateField(null=True)
    receipt = models.ForeignKey(Receipt, on_delete=models.DO_NOTHING, null=True, related_name="+")
    tds = models.DecimalField(max_digits=14, decimal_places=2, null=True)

    objects = InvRctMapQuerySet.as_manager()

    class Meta:
        db_table = "inv_rct_map"
        managed = False
