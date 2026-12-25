from django.core.exceptions import ValidationError
from django.db import models

from .amount_utils import gl_amount_rounded
from .gl_header import GlHeader, GlHeaderBase, GlHeaderKs


class GlLineQuerySet(models.QuerySet):
    def balance(self, account, start, end, *, except_source):
        """Net of the account in the period, debit +, credit -, leaving out one source."""
        lines = self.filter(account=account, header__tran_date__range=(start, end)).exclude(header__source=except_source)
        return lines.aggregate(s=models.Sum("amount"))["s"] or 0


class GlLineBase(models.Model):
    """Journal line: one leg of a GL header."""

    rec_id = models.BigAutoField(primary_key=True)
    line_no = models.PositiveSmallIntegerField()
    line_description = models.CharField(max_length=500, blank=True, default="")
    amount = models.DecimalField(
        max_digits=18,
        decimal_places=2,
        default=0,
        help_text="Signed: debit positive (+), credit negative (−).",
    )
    ym = models.CharField(
        max_length=12,
        blank=True,
        default="",
        db_index=True,
        help_text="Line reporting month (MYYMM; lines before FY26 have M YYYY MM).",
    )
    ym_or = models.CharField(
        max_length=12,
        blank=True,
        default="",
        db_index=True,
        help_text="Overrides ym (MYYMM). On the JK lines a database trigger copies it to ym when it changes.",
    )
    value_ym = models.CharField(
        max_length=12,
        blank=True,
        default="",
        db_index=True,
        help_text="Value month (M YYYY MM as stored).",
    )
    client_id = models.BigIntegerField(blank=True, null=True)
    created_on = models.DateTimeField(auto_now_add=True)
    updated_on = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True
        ordering = ["header", "line_no"]

    def _stored_header_status(self):
        header_model = type(self)._meta.get_field("header").related_model
        return header_model.objects.filter(pk=self.header_id).values_list("status", flat=True).first()

    def save(self, *args, **kwargs):
        header_status = getattr(self.header, "status", None)
        if header_status is None and self.header_id:
            header_status = self._stored_header_status()

        if header_status == GlHeaderBase.Status.AUTHORISED:
            if not self.pk:
                raise ValidationError(
                    "Cannot add lines to an authorised GL header."
                )
            prior = type(self).objects.filter(pk=self.pk).values(
                "header_id",
                "line_no",
                "account_id",
                "line_description",
                "amount",
                "ym",
                "ym_or",
                "value_ym",
            ).first()
            if prior is None:
                raise ValidationError("Cannot modify an authorised GL line.")
            changed_non_value_period = any(
                [
                    prior["header_id"] != self.header_id,
                    prior["line_no"] != self.line_no,
                    prior["account_id"] != self.account_id,
                    prior["line_description"] != self.line_description,
                    gl_amount_rounded(prior["amount"]) != gl_amount_rounded(self.amount),
                    prior["ym"] != self.ym,
                    prior["ym_or"] != self.ym_or,
                ]
            )
            if changed_non_value_period:
                raise ValidationError(
                    "For authorised GL data, only value period can be edited."
                )
        self.amount = gl_amount_rounded(self.amount)
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        header_status = getattr(self.header, "status", None)
        if header_status is None and self.header_id:
            header_status = self._stored_header_status()
        if header_status == GlHeaderBase.Status.AUTHORISED:
            raise ValidationError(
                "Cannot delete lines from an authorised GL header."
            )
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f"{self.header_id} line {self.line_no} {self.account_id}"


class GlLine(GlLineBase):
    """Lines of the firm's book (JK)."""

    header = models.ForeignKey(
        GlHeader,
        on_delete=models.CASCADE,
        related_name="lines",
    )
    account = models.ForeignKey(
        "config.ChartOfAccount",
        on_delete=models.PROTECT,
        related_name="gl_lines",
        to_field="account_code",
        db_column="account_code",
    )
    main_analysis = models.CharField(max_length=200, blank=True, null=True)
    sub_analysis = models.CharField(max_length=50, blank=True, null=True)

    objects = GlLineQuerySet.as_manager()

    class Meta(GlLineBase.Meta):
        abstract = False
        db_table = "journal_entry_items"
        constraints = [
            models.UniqueConstraint(fields=["header", "line_no"], name="gl_line_header_line_no_uniq"),
        ]


class GlLineKs(GlLineBase):
    """Lines of Srinivasan K's own book (KS)."""

    header = models.ForeignKey(
        GlHeaderKs,
        on_delete=models.CASCADE,
        related_name="lines",
    )
    account = models.ForeignKey(
        "config.ChartOfAccount",
        on_delete=models.PROTECT,
        related_name="gl_lines_ks",
        to_field="account_code",
        db_column="account_code",
    )

    class Meta(GlLineBase.Meta):
        abstract = False
        db_table = "journal_entry_items_ks"
        constraints = [
            models.UniqueConstraint(fields=["header", "line_no"], name="gl_line_ks_header_line_no_uniq"),
        ]
