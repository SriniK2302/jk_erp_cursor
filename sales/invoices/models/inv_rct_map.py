from django.db import models

from .invoice import Invoice


class InvRctMapQuerySet(models.QuerySet):
    def copy_invoice_date(self, invoice):
        """The map keeps a copy of the invoice date."""
        return self.filter(invoice=invoice).update(inv_date=invoice.invoice_date)


class InvRctMap(models.Model):
    """Which receipt paid which invoice. Its trigger keeps the amounts received on invoices and receipts."""

    invoice = models.ForeignKey(Invoice, on_delete=models.DO_NOTHING, null=True, related_name="receipt_maps")
    inv_date = models.DateField(null=True)

    objects = InvRctMapQuerySet.as_manager()

    class Meta:
        db_table = "inv_rct_map"
        managed = False
