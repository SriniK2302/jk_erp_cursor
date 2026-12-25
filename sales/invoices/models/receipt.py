from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction

POSTED_FROM_BANK = "Posted from bank "  # start of the remarks of a receipt made by Post Journal Entries


class ReceiptQuerySet(models.QuerySet):
    def fees(self):
        return self.filter(rct_type="Fee")

    def next_ref(self, client, day):
        """'<prefix> YYYYMMDD', then -2, -3. The prefix is the one of the client's latest receipt."""
        latest = self.filter(client=client).order_by("-rct_date", "-pk").values_list("rct_ref", flat=True).first()
        prefix = latest.split()[0] if latest and latest.strip() else client.old_code or client.client_code
        ref = first = f"{prefix} {day:%Y%m%d}"
        number = 1
        while self.filter(rct_ref=ref).exists():
            number += 1
            ref = f"{first}-{number}"
        return ref

    def post_bank_line(self, *, line, client, fy_no):
        """The client's side of a bank receipt; TDS and invoices are matched later."""
        amount = Decimal(str(round(line.net_debit, 2)))
        return self.create(
            rct_ref=self.next_ref(client, line.tran_date),
            rct_date=line.tran_date,
            rct_amt=amount,
            fee_amt=amount,
            rct_type="Fee",
            rct_fy=fy_no,
            remarks=f"{POSTED_FROM_BANK}{line.source_ac_id}",
            client=client,
            bank_line=line,
        )


class Receipt(models.Model):
    """Client ledger: one line per receipt. The GL holds the total in the Sales Ledger control account."""

    rct_ref = models.CharField(max_length=50)
    rct_date = models.DateField(null=True)
    rct_amt = models.DecimalField(max_digits=14, decimal_places=2)
    tds_adj_amt = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    fee_amt = models.DecimalField(max_digits=14, decimal_places=2)
    rct_type = models.CharField(max_length=30)
    rct_fy = models.CharField(max_length=10)
    auth = models.CharField(max_length=1, default="N")
    rct_applied = models.DecimalField(max_digits=14, decimal_places=2, default=0)  # kept by the inv_rct_map trigger
    remarks = models.CharField(max_length=500, default="")
    client = models.ForeignKey(
        "config.Client", to_field="client_code", db_column="client_code", on_delete=models.PROTECT, related_name="receipts"
    )
    tds_reposted = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    adj_amt = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    # set by Post Journal Entries, or by Match with Receipts for a receipt that was there before
    bank_line = models.OneToOneField(
        "bank_transactions.BankTransactionSource", on_delete=models.PROTECT, null=True, related_name="+"
    )

    objects = ReceiptQuerySet.as_manager()

    class Meta:
        db_table = "receipts"
        managed = False

    @property
    def is_made_from_bank_line(self):
        """Made by Post Journal Entries, so it goes when that entry goes. Other receipts are only linked."""
        return self.bank_line_id is not None and self.remarks.startswith(POSTED_FROM_BANK)

    def link_bank_line(self, line):
        self.bank_line = line
        self.save(update_fields=["bank_line"])

    def unlink_bank_line(self):
        if self.is_made_from_bank_line:
            raise ValidationError(f"Receipt {self.rct_ref} was posted from the bank; remove its entry in Post Journal Entries.")
        self.link_bank_line(None)

    def remove(self):
        """Refused once the receipt is matched with invoices or a client statement."""
        try:
            if not self.rct_applied:
                with transaction.atomic():
                    self.delete()
                return
        except IntegrityError:
            pass
        raise ValidationError(f"Receipt {self.rct_ref} is matched with invoices; take off the match first.")
