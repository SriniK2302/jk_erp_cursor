from django.db import models

from .client import Client


class ClientGst(models.Model):
    """Every GSTIN of a client; Client.billing_gstn holds only the one printed on invoices."""

    client = models.ForeignKey(Client, on_delete=models.DO_NOTHING, related_name="gst_numbers")
    gstn = models.CharField(max_length=15)

    class Meta:
        db_table = "client_gst"
        managed = False
