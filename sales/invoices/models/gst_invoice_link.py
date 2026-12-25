from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from .gst_portal_invoice import GstPortalInvoice
from .invoice import Invoice


class GstInvoiceLinkQuerySet(models.QuerySet):
    def live(self):
        return self.filter(removed_on=None)

    def link(self, gst_invoice_pk, invoice_pks, reason, user):
        return self.bulk_create(
            self.model(gst_invoice_id=gst_invoice_pk, invoice_id=pk, reason=reason, linked_by=user) for pk in invoice_pks
        )

    def remove(self, pk, user):
        """Keep the row: it is the record of what was decided and by whom."""
        return self.live().filter(pk=pk).update(removed_by=user, removed_on=timezone.now())


class GstInvoiceLink(models.Model):
    """A user's decision that an invoice in the books is part of one GSTR-1 invoice, with the reason."""

    gst_invoice = models.ForeignKey(GstPortalInvoice, on_delete=models.PROTECT, related_name="links")
    invoice = models.ForeignKey(Invoice, on_delete=models.DO_NOTHING, related_name="gst_links")
    reason = models.TextField()
    linked_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.DO_NOTHING, related_name="+")
    linked_on = models.DateTimeField(default=timezone.now)
    removed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.DO_NOTHING, null=True, related_name="+")
    removed_on = models.DateTimeField(null=True)

    objects = GstInvoiceLinkQuerySet.as_manager()

    class Meta:
        db_table = "gst_invoice_links"
        managed = False
        ordering = ["linked_on", "id"]
        constraints = [
            models.UniqueConstraint(fields=["invoice"], condition=Q(removed_on=None), name="gst_invoice_links_live_invoice")
        ]
