import re

from django.db import models


def _letters_and_digits(text):
    return re.sub(r"[^A-Z0-9#]", "", (text or "").upper())


class BankPostingRule(models.Model):
    """One line of the rule book: a text in the narration decides the account of a bank line."""

    class AppliesTo(models.TextChoices):
        CARD = "CARD", "Firm's credit cards"
        BANK = "BANK", "Firm's bank accounts"
        OWN = "OWN", "Srinivasan K's own accounts"

    applies_to = models.CharField(max_length=4, choices=AppliesTo.choices)
    narration_text = models.CharField(max_length=100)
    account = models.ForeignKey(
        "config.ChartOfAccount",
        on_delete=models.PROTECT,
        related_name="bank_posting_rules",
        to_field="account_code",
        db_column="account_code",
        blank=True,
        null=True,
    )
    cross_posting = models.BooleanField(default=False)
    debit_only = models.BooleanField(default=False, db_default=False)  # only money received
    comes_first = models.BooleanField(default=False, db_default=False)  # a word in the payer's remark that beats the other rules
    amount_from = models.DecimalField(max_digits=14, decimal_places=2, default=0, db_default=0, blank=True)  # only this amount or above
    remark = models.CharField(max_length=200, blank=True, default="")
    updated_on = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "bank_posting_rules"
        ordering = ["applies_to", "narration_text"]
        constraints = [
            models.UniqueConstraint(fields=["applies_to", "narration_text", "amount_from"], name="bank_posting_rules_text_uniq"),
        ]

    def __str__(self):
        return f"{self.applies_to} {self.narration_text}"

    @property
    def key(self):
        """Spaces and signs do not count; # stands for any one digit."""
        return _letters_and_digits(self.narration_text)

    @property
    def is_abbreviation(self):
        """A text with a dot at the end, like Int., is searched as written and at the start of a word: not in PRINT."""
        return self.narration_text.strip().endswith(".")

    @property
    def outcome(self):
        """(account name, cross posting) for the line. Both empty: the user decides each time."""
        return (self.account.account_name if self.account_id else "", self.cross_posting)

    @classmethod
    def book(cls):
        """All rules, ready for ``find``: scope -> [(pattern, key length, rule)]."""
        book = {}
        for rule in cls.objects.select_related("account"):
            pattern = re.compile(rule.key.replace("#", "[0-9]"))
            if rule.is_abbreviation:
                pattern = re.compile(rf"(?<![A-Z]){re.escape(rule.narration_text.strip().upper())}")
            book.setdefault(rule.applies_to, []).append((pattern, len(rule.key), rule))
        return book

    @staticmethod
    def find(book, line):
        """
        The rule with the longest text wins; two equally long rules that disagree give none.
        Of equally long ones, the highest ``amount_from`` wins: BOOKMYSHOW from 1,000 beats BOOKMYSHOW for any amount.

        A ``comes_first`` rule, like TRAVEL, beats them: "LUNCH IN TRAVEL" is travel, not lunch. It looks only in the
        remark at the end of a UPI narration, not in the name of the payee (ABC TRAVELS).
        """
        # some card statement PDFs give a space as "(cid:1)"
        narration = re.sub(r"\(cid:\d+\)|#", "", line.narration or "").upper()
        text = _letters_and_digits(narration)
        remark = _letters_and_digits(narration.rsplit("-", 1)[-1]) if narration.startswith("UPI-") else text
        hits = [
            ((rule.comes_first, size, rule.amount_from), rule)
            for pattern, size, rule in book.get(line.source_ac.rule_scope, ())
            if (line.net_debit > 0 or not rule.debit_only)
            and round(abs(line.net_debit), 2) >= rule.amount_from
            and pattern.search(narration if rule.is_abbreviation else remark if rule.comes_first else text)
        ]
        if not hits:
            return None
        longest = max(size for size, _ in hits)
        best = [rule for size, rule in hits if size == longest]
        return best[0] if len({rule.outcome for rule in best}) == 1 else None
