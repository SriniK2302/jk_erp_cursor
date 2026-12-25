from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models


class GlHeaderBase(models.Model):
    """Journal header: one logical GL transaction (voucher / document)."""

    class Source(models.TextChoices):
        SALES = "Sales", "Sales"
        PURCHASES = "Purchases", "Purchases"
        PAYROLL = "Payroll", "Payroll"
        FA = "FA", "FA"
        JV = "JV", "JV"
        CASH = "Cash", "Cash"
        BANK = "Bank", "Bank"
        OTHER = "Other", "Other"

    class Status(models.TextChoices):
        FRESH = "fresh", "Fresh"
        AUTHORISED = "authorised", "Authorised"

    rec_id = models.BigAutoField(primary_key=True)
    tran_date = models.DateField(db_index=True)
    tran_id = models.CharField(
        max_length=40,
        db_index=True,
        help_text="Business transaction id (document / batch id within source).",
    )
    source = models.CharField(max_length=20, choices=Source.choices, db_index=True)
    narration = models.TextField(blank=True, default="")
    ym = models.CharField(
        max_length=12,
        blank=True,
        default="",
        db_index=True,
        help_text="Reporting month key, e.g. M YYYY MM as stored by your convention.",
    )
    line_count = models.PositiveIntegerField(default=0)
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.FRESH,
        db_index=True,
    )
    fy = models.CharField(max_length=4, blank=True, null=True)
    book = models.CharField(max_length=20, blank=True, null=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_%(class)s_set",
    )
    created_on = models.DateTimeField(auto_now_add=True)
    updated_on = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
        ordering = ["-tran_date", "-rec_id"]

    def __str__(self):
        return f"{self.source} {self.tran_id} @ {self.tran_date}"

    def save(self, *args, **kwargs):
        if self.pk:
            prior = type(self).objects.filter(pk=self.pk).values("status").first()
            if prior and prior["status"] == self.Status.AUTHORISED:
                raise ValidationError(
                    "Authorised GL header cannot be edited. Create a reversal/adjustment entry instead."
                )
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        if self.status == self.Status.AUTHORISED:
            raise ValidationError(
                "Authorised GL header cannot be deleted. Create a reversal entry instead."
            )
        return super().delete(*args, **kwargs)


class GlHeaderQuerySet(models.QuerySet):
    def tds(self):
        """The journals of tax the clients deducted: Dr tax deducted, Cr the client. One per receipt, and one for each later difference."""
        return self.filter(source="Journal", tran_id__startswith="Journal TDS ")

    def next_tds_tran_id(self):
        numbers = [int(t.split()[-1]) for t in self.tds().values_list("tran_id", flat=True) if t.split()[-1].isdigit()]
        return f"Journal TDS {max(numbers, default=0) + 1}"

    def tds_in_gl(self, narrations):
        """Narration, "TDS on <receipt no.>" -> the credit of all its TDS journals."""
        found = self.tds().filter(narration__in=narrations, lines__amount__lt=0)
        return {n: -total for n, total in found.values_list("narration").annotate(models.Sum("lines__amount")).order_by()}


class GlHeader(GlHeaderBase):
    """Entries of the firm's book (JK)."""

    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="created_gl_headers",
    )

    objects = GlHeaderQuerySet.as_manager()

    class Meta(GlHeaderBase.Meta):
        abstract = False
        db_table = "journal_entries"


class GlHeaderKs(GlHeaderBase):
    """Entries of Srinivasan K's own book (KS)."""

    class Meta(GlHeaderBase.Meta):
        abstract = False
        db_table = "journal_entries_ks"
