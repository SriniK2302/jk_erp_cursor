from django.db import models
from django.db.models.functions import Concat
from django.utils.functional import cached_property

from gl.journal.models import GlHeader

from .invoice import GL_FROM, Invoice


class CreditNoteQuerySet(models.QuerySet):
    def with_gl_entry(self):
        """Adds ``in_gl``: the credit note has its own journal entry."""
        entry = GlHeader.objects.filter(
            source=GlHeader.Source.SALES, tran_id=Concat(models.Value(CreditNote.TRAN_ID_PREFIX), models.OuterRef("cn_no"))
        )
        return self.annotate(in_gl=models.Exists(entry))

    def posted(self):
        return self.with_gl_entry().filter(in_gl=True)

    def to_post(self):
        """Not in GL yet; the earlier books are never posted."""
        return self.with_gl_entry().filter(in_gl=False, cn_date__gte=GL_FROM)

    def totals(self):
        return self.aggregate(tv=models.Sum("cn_tv"), taxes=models.Sum("tax"), gross=models.Sum("cn_gross"))

    def posted_gross_by_invoice(self, *, up_to):
        """Invoice number -> its credit notes in GL, dated on or before ``up_to``."""
        found = self.posted().filter(cn_date__lte=up_to).values("inv_no").annotate(total=models.Sum("cn_gross"))
        return {row["inv_no"]: row["total"] for row in found}

    def numbers_by_invoice(self):
        """Invoice number -> its credit note numbers."""
        numbers = {}
        for inv_no, cn_no in self.order_by("cn_date", "cn_no").values_list("inv_no", "cn_no"):
            numbers.setdefault(inv_no, []).append(cn_no)
        return numbers


class CreditNote(models.Model):
    TRAN_ID_PREFIX = "CN "  # of its journal entry

    cn_no = models.CharField(max_length=50)
    cn_date = models.DateField(null=True)
    cn_fy = models.CharField(max_length=10)
    inv_no = models.CharField(max_length=50)
    cn_tv = models.DecimalField(max_digits=14, decimal_places=2)
    tax = models.DecimalField(max_digits=14, decimal_places=2)
    cn_gross = models.DecimalField(max_digits=14, decimal_places=2)
    remarks = models.CharField(max_length=500, default="")
    is_fy_closed = models.CharField(max_length=1, default="N")
    client = models.ForeignKey(
        "config.Client", to_field="client_code", db_column="client_code", on_delete=models.PROTECT, related_name="credit_notes"
    )

    objects = CreditNoteQuerySet.as_manager()

    class Meta:
        db_table = "credit_notes"
        managed = False

    @property
    def tran_id(self):
        return f"{self.TRAN_ID_PREFIX}{self.cn_no}"

    @property
    def gl_status(self):
        """Needs ``with_gl_entry``."""
        if self.in_gl:
            return "Posted"
        return "Not posted" if self.cn_date and self.cn_date >= GL_FROM else "Earlier books"

    @cached_property
    def invoice(self):
        return Invoice.objects.filter(invoice_no=self.inv_no).first()

    def is_whole(self, invoice):
        return (self.cn_tv, self.tax, self.cn_gross) == (invoice.inv_taxable_value, invoice.taxes, invoice.inv_gross)

    @property
    def why_not_postable(self):
        """Empty when a journal entry can be made for this credit note alone. Needs ``with_gl_entry``."""
        if self.gl_status == "Posted":
            return "already posted to GL"
        if self.gl_status == "Earlier books":
            return "from a year before FY26"
        if self.invoice is None:
            return f"invoice {self.inv_no} not found"
        if not self.invoice.posted_gl_header_id:
            return f"post invoice {self.inv_no} first"
        # shortcut: whole-invoice credit notes only, extend when a part credit note has to go to GL
        if not self.is_whole(self.invoice):
            return f"it is for a part of invoice {self.inv_no}"
        return ""
