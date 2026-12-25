import re

from django.db import models
from django.db.models import F, Value
from django.db.models.functions import Coalesce


# How the banks write our own names in a transfer, in capitals without spaces and signs.
OWN_NAMES = ("SRINIVASAN", "SRINI864", "SRINIICICI", "JAGANNAT", "MSJNK", "SELF", "OWNAC", "OWNMB")
BANK_NAMES = {"HDFC": ("HDFC",), "ICICI": ("ICIC",), "KOTAK": ("KKBK", "KOTAK")}


class BankTransactionSource(models.Model):
    source_ac = models.ForeignKey(
        "bank_transactions.SourceBankCashAc",
        to_field="source_ac",
        db_column="source_ac",
        on_delete=models.PROTECT,
        related_name="transactions",
    )
    tran_date = models.DateField()
    narration = models.CharField(max_length=1000, blank=True, null=True)
    debit = models.FloatField(blank=True, null=True)
    credit = models.FloatField(blank=True, null=True)
    net_debit = models.GeneratedField(
        expression=Coalesce(F("debit"), Value(0.0)) - Coalesce(F("credit"), Value(0.0)),
        output_field=models.FloatField(),
        db_persist=True,
    )
    closing_balance = models.FloatField(blank=True, null=True)
    reference = models.CharField(max_length=100, blank=True, null=True)
    value_date = models.DateField()
    tran_id = models.CharField(max_length=100, blank=True, null=True)
    fb_mapped = models.CharField(max_length=10, blank=True, null=True)
    posting_fb = models.CharField(max_length=10, blank=True, null=True)
    gl_account = models.CharField(max_length=150, blank=True, null=True)
    main_analysis = models.CharField(max_length=50, blank=True, null=True)
    sub_analysis = models.CharField(max_length=50, blank=True, null=True)
    tertiary_analysis = models.CharField(max_length=50, blank=True, null=True)
    ym = models.CharField(max_length=5, blank=True, null=True)
    # cross posting: Y when the line belongs to the other book than its account
    use_alternate_posting_book = models.CharField(max_length=1, blank=True, null=True)
    posted_to_jv = models.CharField(max_length=1, blank=True, null=True)
    # the other side of a transfer between two of our accounts; both lines point to each other
    contra = models.OneToOneField("self", on_delete=models.SET_NULL, blank=True, null=True, related_name="+")
    account_type = models.CharField(max_length=2, blank=True, null=True)

    @property
    def journal_tran_id(self):
        """Number of this line's journal entry; with tran_date it finds the entry, and the entry finds the line."""
        return f"BT {self.tran_id}"

    @property
    def is_cross_posted(self):
        return self.use_alternate_posting_book == "Y"

    def journal_accounts(self, *, chosen, bank, partners):
        """
        Book -> accounts of (this side, other side). This side gets net_debit, the other side the opposite.

        ``partners``: in each book, the current account with the other one.
        Cross posted lines belong to the other book: the home book posts bank against its partner account,
        the other book posts its partner account against the chosen account (once one is chosen).
        """
        home = self.source_ac.posting_book
        if not self.is_cross_posted:
            return {home: (bank, chosen)}
        other = self.source_ac.other_book
        accounts = {home: (bank, partners[home])}
        if chosen is not None:
            accounts[other] = (partners[other], chosen)
        return accounts

    @property
    def journal_narration(self):
        """Narration of the journal entry: the bank's own, and for a matched transfer from where to where."""
        narration = self.narration or ""
        if not self.contra_id:
            return narration
        if self.contra.source_ac_id == self.source_ac_id:
            return f"Returned cheque, contra {self.contra.journal_tran_id}. Bank narration: {narration}"
        paid, received = (self, self.contra) if self.net_debit < 0 else (self.contra, self)
        return (
            f"Transfer from {paid.source_ac_id} to {received.source_ac_id}, "
            f"contra {self.contra.journal_tran_id} of {self.contra.tran_date:%d-%m-%Y}. Bank narration: {narration}"
        )

    @property
    def reference_numbers(self):
        """Last 8 digits of the bank reference numbers (9 digits or longer): two banks write the start differently."""
        numbers = (number.lstrip("0") for number in re.findall(r"\d{9,}", f"{self.narration or ''} {self.reference or ''}"))
        return {number[-8:] for number in numbers if len(number) >= 9}

    def names_account(self, account):
        """The narration has the number of this bank account; cards are masked, so their last 4 digits count."""
        number, narration = account.source_ac.split()[-1], self.narration or ""
        return any(n.endswith(number) for n in re.findall(r"\d{9,}", narration)) or any(
            n == number[-4:] for n in re.findall(r"[Xx]{3,}(\d{4})(?!\d)", narration)
        )

    def is_returned_cheque_with(self, other):
        """A returned cheque is in the same account twice on one day: paid, and taken back."""
        return (
            self.source_ac_id == other.source_ac_id
            and self.tran_date == other.tran_date
            and abs(self.net_debit + other.net_debit) < 0.005
            and all("CHQ RETURN" in (line.narration or "").upper() for line in (self, other))
        )

    def transfer_proof(self, other, *, accounts):
        """
        How the bank shows that the money moved between these two lines' accounts; the amount alone never does.

        3: the same reference number. 2: one side has the other's account number, or a returned cheque in one account.
        1: one side has our own name, and names the other's bank when that is another bank.
        0: no proof, money received before it was paid, or a side names a third account of ours
        (``accounts``: all of them).
        """
        if self.source_ac_id == other.source_ac_id:
            return 2 if self.is_returned_cheque_with(other) else 0
        paid, received = (self, other) if self.net_debit < 0 else (other, self)
        if received.tran_date < paid.tran_date:
            return 0
        if self.reference_numbers & other.reference_numbers:
            return 3
        sides = ((self, other), (other, self))
        if any(line.names_account(to.source_ac) for line, to in sides):
            return 2
        own = {self.source_ac_id, other.source_ac_id}
        if any(line.names_account(a) for a in accounts if a.source_ac not in own for line, _ in sides):
            return 0
        for line, to in sides:
            text = re.sub(r"[^A-Z0-9]", "", (line.narration or "").upper())
            bank, to_bank = line.source_ac_id.split()[0], to.source_ac_id.split()[0]
            if any(name in text for name in OWN_NAMES) and (
                bank == to_bank or any(name in text for name in BANK_NAMES.get(to_bank, (to_bank,)))
            ):
                return 1
        return 0

    class Meta:
        db_table = "bank_transactions_source"
        ordering = ["source_ac", "tran_date"]

    def __str__(self):
        return f"{self.source_ac_id} {self.tran_date} {self.reference or ''}".strip()
    