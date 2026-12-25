from django.db import models


class SourceBankCashAc(models.Model):
    class AccountType(models.TextChoices):
        SAVINGS = "SB", "Savings Bank"
        CURRENT = "CA", "Current Account"
        CREDIT_CARD = "CC", "Credit Card"
        CASH_CREDIT = "CD", "Cash Credit"
        OVERDRAFT = "OD", "Overdraft"

    source_ac = models.CharField(max_length=15, unique=True)
    bank_name = models.CharField(max_length=50, blank=True, default="")
    account_type = models.CharField(
        max_length=2, blank=True, default="", choices=AccountType.choices
    )
    fb_code = models.CharField(max_length=5)
    # JK: the firm's account. KS: Srinivasan K's own account.
    posting_book = models.CharField(max_length=10, blank=True, null=True)

    class Meta:
        db_table = "source_bank_cash_acs"
        ordering = ["source_ac"]

    def __str__(self):
        return self.source_ac

    @property
    def is_firm_account(self):
        return self.posting_book == "JK"

    @property
    def other_book(self):
        return "KS" if self.is_firm_account else "JK"

    @property
    def rule_scope(self):
        """Which part of the rule book (BankPostingRule.applies_to) this account uses."""
        if not self.is_firm_account:
            return "OWN"
        return "CARD" if self.account_type == self.AccountType.CREDIT_CARD else "BANK"

    @property
    def ledger_account_name(self):
        """ICICI CA 123456 is ICICI 123456 in the chart of accounts."""
        parts = self.source_ac.split()
        return f"{parts[0]} {parts[-1]}"

    @classmethod
    def for_fy(cls, fy):
        """Accounts with a transaction, or an opening balance that is not zero, in ``fy``."""
        from ..services.summary_report import calendar_months_in_fiscal_year

        months = [m["ym"] for m in calendar_months_in_fiscal_year(fy)]
        has_transaction = models.Q(
            transactions__tran_date__range=(fy.start_date, fy.end_date)
        )
        has_opening = models.Q(opening_balance__ym__in=months) & (
            models.Q(opening_balance__ob__gt=0) | models.Q(opening_balance__ob__lt=0)
        )
        return cls.objects.filter(has_transaction | has_opening).distinct()
    