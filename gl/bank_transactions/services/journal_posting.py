"""Post bank lines to the journal of each book (JK, KS), and change or remove those entries later."""

from __future__ import annotations

from copy import copy
from dataclasses import dataclass
from datetime import date, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction

from config.models import ChartOfAccount, SalesLedgerSettings
from gl.journal.models import GlHeader, GlHeaderKs
from gl.journal.posting import (
    GlAuthorisedVoucherChange,
    GlAuthorisedVoucherLineSpec,
    GlAuthorisedVoucherPosting,
    GlTbDeltaPosting,
)
from gl.journal.tb_sync import fiscal_year_for_tran_date
from sales.clients.models import Client
from sales.invoices.models import Receipt

from ..models import BankPostingRule, BankTransactionSource, SourceBankCashAc

JOURNALS = {"JK": GlHeader, "KS": GlHeaderKs}
# In each book, the current account with the other one; cross postings go through it.
PARTNER_ACCOUNTS = {"JK": "Srinivasan K, Current Account", "KS": "MSJNK, Current Account"}
# Reserved accounts: posting one side of the transfer posts the other side too.
INTERUNIT = {"JK": "MSJNk Inter Bank Transfer", "KS": "KS IB Transfer"}  # between two accounts of the same book
OWNER_TRANSFER = "MSJNK-KS Transfer"  # between a JK account and a KS account
TRANSFER_ACCOUNTS = {*INTERUNIT.values(), OWNER_TRANSFER}
# Years up to FY25 were posted from the old books, with other BT numbers.
FIRST_DATE = date(2025, 4, 1)


# Search for contra only suggests, so it looks further than the 5 days Post uses: a cheque can take a week to clear.
CONTRA_GAP = timedelta(days=10)


def transfer_account(line, contra) -> str:
    """The reserved account for a transfer between these two lines' bank accounts."""
    book = line.source_ac.posting_book
    return INTERUNIT[book] if book == contra.source_ac.posting_book else OWNER_TRANSFER


def entries_for(lines) -> dict[int, dict[str, GlHeader | GlHeaderKs]]:
    """Bank line pk -> {book: its journal entry}. Lines without an entry are left out."""
    by_key = {(line.journal_tran_id, line.tran_date): line.pk for line in lines if line.tran_id}
    found = {}
    for book, journal in JOURNALS.items():
        headers = journal.objects.filter(
            source=GlHeader.Source.BANK,
            tran_date__gte=FIRST_DATE,
            tran_id__in=[tran_id for tran_id, _ in by_key],
        ).prefetch_related("lines__account")
        for header in headers:
            pk = by_key.get((header.tran_id, header.tran_date))
            if pk is not None:
                found.setdefault(pk, {})[book] = header
    return found


def is_receipt(entries) -> bool:
    """Fee receipts carry the client; they are never changed or used as a contra, at most removed."""
    return any(item.client_id for header in entries.values() for item in header.lines.all())


def receipts_for(lines) -> dict[int, Receipt]:
    """Bank line pk -> its client receipt."""
    found = Receipt.objects.filter(bank_line__in=[line.pk for line in lines]).select_related("client")
    return {receipt.bank_line_id: receipt for receipt in found}


STEPS = {"contra": "1 Contra", "receipts": "2 Receipts", "others": "3 Others"}


def steps_of(line, *, entries, receipt, contras, control) -> dict[str, bool]:
    """
    The posting steps a bank line is in -> whether it is done there.

    A line with only a possible contra is in Others too: the same amount in another account can be a coincidence.
    """
    if receipt is not None:
        accounts = {item.account_id for header in entries.values() for item in header.lines.all()}
        return {"receipts": control is not None and control.account_code in accounts}
    if line.contra_id:
        return {"contra": True}
    steps = {"others": bool(entries)}
    if contras:
        steps["contra"] = False
    return steps


def takes_client(line) -> bool:
    """Clients pay into the firm's accounts."""
    return line.source_ac.posting_book == "JK" and line.net_debit > 0


@dataclass
class PostingResult:
    posted: int = 0
    changed: int = 0
    removed: int = 0
    contras: int = 0
    without_contra: int = 0
    without_ks_account: int = 0
    receipts: int = 0

    def __str__(self):
        text = f"{self.posted} journal entries posted, {self.changed} changed, {self.removed} removed."
        if self.receipts:
            text += f" {self.receipts} client receipts posted."
        if self.contras:
            text += f" {self.contras} transfers have their contra."
        if self.without_contra:
            text += f" {self.without_contra} transfers have no contra yet: the other account has no matching transaction."
        if self.without_ks_account:
            text += f" {self.without_ks_account} cross postings are only in the JK journal: choose an account to post them in the KS journal."
        return text


class BankJournalPostingOrchestrator:
    """One object per request: it keeps the loaded lines and entries in step while it posts."""

    def __init__(self) -> None:
        self._vouchers = {book: GlAuthorisedVoucherPosting(header_model=m) for book, m in JOURNALS.items()}
        self._change = GlAuthorisedVoucherChange()
        self._tb_delta = GlTbDeltaPosting()

    @transaction.atomic
    def post(self, *, choices: dict[int, tuple[str, bool]], user, clients: dict[int, str] | None = None) -> PostingResult:
        """
        ``choices``: line pk -> (account name, cross posting). All or none.

        ``clients``: line pk -> client short name. These lines go to the Sales Ledger control account and to receipts.
        """
        lines = self._load(choices)
        self._user = user
        self._result = PostingResult()
        self._accounts = {a.account_name: a for a in ChartOfAccount.objects.all()}
        self._accounts_lower = {name.lower(): a for name, a in self._accounts.items()}
        clients = {pk: name.strip() for pk, name in (clients or {}).items() if name.strip()}
        by_name = {c.client_short_name: c for c in Client.objects.filter(client_short_name__in=clients.values())}
        errors = []
        for line in lines:
            name, cross = choices[line.pk]
            client_name = clients.get(line.pk)
            client = by_name.get(client_name)
            if client_name and client is None:
                problem = f"{client_name} is not in Clients."
            else:
                problem = self._post_line(line, name.strip(), cross, client)
            if problem:
                errors.append(f"{line.tran_date:%d-%m-%Y} {(line.narration or '')[:40]}: {problem}")
        if errors:
            raise ValidationError(errors)
        return self._result

    @transaction.atomic
    def remove(self, *, pks) -> int:
        """Take the entries, with their contra entries and client receipts, out; the lines can be posted again."""
        self._result = PostingResult()
        for line in self._load(pks, with_receipts=True):
            self._release_contra(line)
            self._remove_entries(line)
        return self._result.removed

    @transaction.atomic
    def fill_accounts(self, *, pks, typed=None) -> tuple[int, int]:
        """
        Fill account and cross posting on these lines, the rows on the screen; posted lines stay, nothing is posted.

        ``typed``: line pk -> (account name, cross posting) as the user left them on the screen; these are kept.
        Lines still blank take their rule from the rule book. Returns (lines changed, lines still without account).
        """
        lines = list(
            BankTransactionSource.objects.select_for_update(of=("self",))
            .select_related("source_ac")
            .filter(pk__in=list(pks), tran_date__gte=FIRST_DATE)
        )
        if not lines:
            raise ValidationError("Select a month first; only the rows on the screen are filled.")
        entries = entries_for(lines)
        receipts = receipts_for(lines)  # these go to the control account
        chart = set(ChartOfAccount.objects.values_list("account_name", flat=True))
        book = BankPostingRule.book()
        typed = typed or {}
        changed = open_lines = 0
        for line in lines:
            if line.pk in entries or line.pk in receipts:
                continue
            before = (line.gl_account or "", line.is_cross_posted)
            name, cross = typed.get(line.pk, before)
            name = name.strip()
            if name and name != before[0] and name not in chart:
                raise ValidationError(f"{name} is not in the Chart of Accounts.")
            if not name:
                rule = BankPostingRule.find(book, line)
                if rule is not None and (rule.cross_posting or not cross):  # a cross tick the rule does not have is the user's
                    name, cross = rule.outcome
            if (name, cross) != before:
                line.gl_account = name or None
                line.use_alternate_posting_book = "Y" if cross else ""
                line.save(update_fields=["gl_account", "use_alternate_posting_book"])
                changed += 1
            if not name and not cross:
                open_lines += 1
        return changed, open_lines

    def _load(self, pks, *, with_receipts=False) -> list[BankTransactionSource]:
        lines = list(
            BankTransactionSource.objects.select_for_update(of=("self",))
            .select_related("source_ac")
            .filter(pk__in=list(pks), tran_date__gte=FIRST_DATE)
            .order_by("tran_date", "pk")
        )
        if not lines or len(lines) != len(set(pks)):
            raise ValidationError("Tick at least one transaction from FY26 onwards.")
        self._lines = {line.pk: line for line in lines}
        self._entries = entries_for(lines)
        self._receipts = receipts_for(lines)
        self._control = SalesLedgerSettings.get_solo().sales_ledger_control_account
        for pk, entries in self._entries.items():
            # an old entry credits the client's own account; Post moves it to the control account
            steps = steps_of(
                self._lines[pk], entries=entries, receipt=self._receipts.get(pk), contras=[], control=self._control
            )
            if steps.get("receipts") and not with_receipts:
                raise ValidationError(f"{self._lines[pk].journal_tran_id} is a client receipt; remove its entry first.")
            if pk not in self._receipts and is_receipt(entries):
                raise ValidationError("A ticked transaction is a fee receipt; it is posted from Receipts.")
        return lines

    def _post_line(self, line, name, cross, client=None) -> str | None:
        """Post or change one line in both journals, and its contra. Returns the problem, if any."""
        line.use_alternate_posting_book = "Y" if cross else ""
        chosen = self._accounts.get(name)
        bank = self._accounts_lower.get(line.source_ac.ledger_account_name.lower())
        receipt = self._receipts.get(line.pk)
        if receipt is not None and receipt.client != client:
            return f"it is matched with receipt {receipt.rct_ref}; choose the client {receipt.client.client_short_name}."
        problem = self._problem(line, name, chosen, bank) if client is None else self._client_problem(line, name, bank)
        if problem:
            return problem
        if client is not None:
            chosen, name = self._control, self._control.account_name
        before = line.gl_account
        line.gl_account = name or None
        if client is not None and line.pk in self._entries:
            self._release_contra(line)
            self._remove_entries(line)  # posted to another account before
        self._write_entries(line, chosen, bank, client)
        if cross and chosen is None:
            self._result.without_ks_account += 1

        transfer = chosen if name in TRANSFER_ACCOUNTS else None
        if line.contra_id and (transfer is None or name != before):
            self._release_contra(line)
        if transfer and line.contra_id:
            self._post_matched(line, transfer)
        elif transfer:
            if self._post_contra(line, transfer):
                self._result.contras += 1
            else:
                self._result.without_contra += 1
        # the link may have been made or taken off after the entries were written
        for side in (line, line.contra) if line.contra_id else (line,):
            for header in self._entries[side.pk].values():
                if header.narration != side.journal_narration:
                    self._change.replace_narration(header=header, narration=side.journal_narration)
        return None

    def _client_problem(self, line, name, bank) -> str | None:
        if self._control is None:
            return "choose the Sales Ledger control account in Sales Ledger Settings first."
        if not takes_client(line):
            return "a client receipt is money received in a JK account."
        if line.is_cross_posted:
            return "a client receipt is not a cross posting; take off the tick."
        if name and name != self._control.account_name:
            return f"a client receipt goes to {self._control.account_name}; take off {name} or the client."
        return self._problem(line, self._control.account_name, self._control, bank, for_client=True)

    def _problem(self, line, name, chosen, bank, *, for_client=False) -> str | None:
        source = line.source_ac
        if source.posting_book not in JOURNALS:
            return f"{source.source_ac} belongs to neither the JK nor the KS book."
        if not line.tran_id:
            return "the transaction has no number."
        if not line.net_debit:
            return "the amount is zero."
        if bank is None:
            return f"add {source.ledger_account_name} to the Chart of Accounts first."
        if name and chosen is None:
            return f"{name} is not in the Chart of Accounts."
        if chosen is not None and chosen == self._control and not for_client:
            return "choose the client."
        if chosen is None and not (source.is_firm_account and line.is_cross_posted):
            return "choose the account."
        if name in TRANSFER_ACCOUNTS and line.is_cross_posted:
            return "a transfer is not a cross posting; take off the tick."
        other_partner = PARTNER_ACCOUNTS[source.other_book] if line.is_cross_posted else None
        if chosen is not None and (chosen == bank or name == other_partner):
            return "debit and credit are the same account."
        return None

    def _write_entries(self, line, chosen, bank, client=None) -> None:
        """Bring the line's entries in both journals to what it should have."""
        partners = {book: self._accounts[name] for book, name in PARTNER_ACCOUNTS.items() if name in self._accounts}
        if line.is_cross_posted and len(partners) < len(PARTNER_ACCOUNTS):
            raise ValidationError("Add " + " and ".join(PARTNER_ACCOUNTS.values()) + " to the Chart of Accounts first.")
        wanted = line.journal_accounts(chosen=chosen, bank=bank, partners=partners)
        have = self._entries.setdefault(line.pk, {})
        for book in JOURNALS:
            header, sides = have.get(book), wanted.get(book)
            if sides is None:
                if header is not None:
                    self._change.remove(header=have.pop(book))
                    self._result.removed += 1
            elif header is None:
                have[book] = self._post_new(line, book, sides, client)
                self._result.posted += 1
            else:
                codes = {i: a.account_code for i, a in enumerate(sides, 1)}
                if codes != dict(header.lines.values_list("line_no", "account_id")):
                    self._change.replace_accounts(header=header, accounts=codes)
                    self._result.changed += 1
        line.posted_to_jv = "Y"
        line.save(update_fields=["gl_account", "use_alternate_posting_book", "posted_to_jv"])

    def _post_new(self, line, book, sides, client) -> GlHeader | GlHeaderKs:
        fy = fiscal_year_for_tran_date(line.tran_date)
        if fy is None:
            raise ValidationError(f"No financial year for {line.tran_date:%d-%m-%Y}.")
        ym = f"M {line.tran_date:%Y %m}"
        narration = line.journal_narration
        header = self._vouchers[book].execute(
            tran_date=line.tran_date,
            tran_id=line.journal_tran_id,
            source=GlHeader.Source.BANK,
            narration=narration,
            header_ym=ym,
            line_specs=[
                GlAuthorisedVoucherLineSpec(
                    account=account, amount=amount, line_description=narration[:500], ym=ym, rm_or="", client_id=client_id
                )
                for account, amount, client_id in zip(
                    sides, (line.net_debit, -line.net_debit), (None, client and client.pk)
                )
            ],
            created_by=self._user,
            fy=fy.fy_no,
            book="Bank",
        )
        if book == "JK":  # the KS journal has no TB tables
            self._tb_delta.execute(header=header)
        if client is not None and line.pk not in self._receipts:  # else matched with a receipt already there
            self._receipts[line.pk] = Receipt.objects.post_bank_line(line=line, client=client, fy_no=fy.fy_no)
            self._result.receipts += 1
        return header

    def _remove_entries(self, line) -> None:
        receipt = self._receipts.get(line.pk)
        if receipt is not None and receipt.is_made_from_bank_line:
            self._receipts.pop(line.pk).remove()
        for header in self._entries.pop(line.pk, {}).values():
            self._change.remove(header=header)
            self._result.removed += 1
        line.posted_to_jv = "N"
        line.save(update_fields=["posted_to_jv"])

    def _post_contra(self, line, transfer) -> bool:
        """Find the same transfer in the other account, post it, and link the two lines."""
        name = transfer.account_name
        found = self._contras_of(line, name)
        if not found:
            return False
        contra = found[0]
        nearest = abs(contra.tran_date - line.tran_date)
        if any(c.source_ac_id != contra.source_ac_id and abs(c.tran_date - line.tran_date) == nearest for c in found):
            return False  # two accounts fit; the user posts the right one and it is linked then
        self._lines[contra.pk] = contra
        contra.gl_account = name
        self._write_contra(contra, transfer)
        line.contra, contra.contra = contra, line
        line.save(update_fields=["contra"])
        contra.save(update_fields=["contra"])
        return True

    def _post_matched(self, line, transfer) -> None:
        """Post the other side of a pair the user matched, if it is not posted yet."""
        contra = self._lines.setdefault(line.contra_id, line.contra)
        if contra.pk not in self._entries:
            self._entries.update(entries_for([contra]))
        if not self._entries.get(contra.pk):
            self._write_contra(contra, transfer)
            self._result.contras += 1

    def _write_contra(self, contra, transfer) -> None:
        bank = self._accounts_lower.get(contra.source_ac.ledger_account_name.lower())
        if bank is None:
            raise ValidationError(f"Add {contra.source_ac.ledger_account_name} to the Chart of Accounts first.")
        self._write_entries(contra, transfer, bank)

    def _contras_of(self, line, name) -> list[BankTransactionSource]:
        """Lines that can be the other side of ``line`` for this reserved account, best match first."""
        found = [
            self._lines.get(c.pk, c)
            for c in self.search_contra([line], {}).get(line.pk, [])
            if transfer_account(line, c) == name
        ]
        for pk, entries in entries_for(found).items():
            self._entries.setdefault(pk, entries)
        return [c for c in found if not c.contra_id and (c.gl_account or name) == name and not c.is_cross_posted]

    def search_contra(self, lines, entries) -> dict[int, list[BankTransactionSource]]:
        """
        Line pk -> lines of other bank accounts with the opposite amount, up to CONTRA_GAP apart;
        for a returned cheque, the other side in the same account.
        Only with proof of a transfer (``transfer_proof``), and only the best proof either side has.
        ``same_reference``: the same reference number in both narrations. Nearest date first.

        For the user to look at; saves nothing. Lines without a match are left out.
        """
        if not lines:
            return {}
        days = [line.tran_date for line in lines]
        others = [
            other
            for other in BankTransactionSource.objects.filter(
                tran_date__range=(max(min(days) - CONTRA_GAP, FIRST_DATE), max(days) + CONTRA_GAP),
                source_ac__posting_book__in=JOURNALS,
                contra=None,
            ).select_related("source_ac")
            if other.tran_id and other.net_debit
        ]
        entries = entries | entries_for(others)
        receipts = receipts_for([*lines, *others])

        def is_open(line, name):
            # a client receipt is no transfer; a posted line can only be matched when it already is on that transfer account
            if line.pk in receipts:
                return False
            return line.pk not in entries or (line.gl_account == name and not is_receipt(entries[line.pk]))

        by_amount = {}
        for other in others:
            by_amount.setdefault(round(other.net_debit, 2), []).append(other)
        accounts = list(SourceBankCashAc.objects.all())
        proofs = {}

        def proof_of(line):
            """Pk of each line it can be matched with -> proof."""
            if line.pk not in proofs:
                found = {
                    other.pk: line.transfer_proof(other, accounts=accounts)
                    for other in by_amount.get(round(-line.net_debit, 2), [])
                    if abs(other.tran_date - line.tran_date) <= CONTRA_GAP
                    and is_open(line, transfer_account(line, other))
                    and is_open(other, transfer_account(line, other))
                }
                proofs[line.pk] = {pk: proof for pk, proof in found.items() if proof}
            return proofs[line.pk]

        found = {}
        for line in lines:
            if line.contra_id or not line.tran_id or not line.net_debit or line.source_ac.posting_book not in JOURNALS:
                continue
            proof = proof_of(line)
            matches = [
                other
                for other in by_amount.get(round(-line.net_debit, 2), [])
                if other.pk in proof and proof[other.pk] == max([*proof.values(), *proof_of(other).values()])
            ]
            if matches:
                # copies: one line can be suggested for several, each with its own same_reference and posts_to
                matches = [copy(other) for other in matches]
                for other in matches:
                    other.same_reference = proof[other.pk] == 3
                    other.posts_to = transfer_account(line, other)
                found[line.pk] = sorted(
                    matches,
                    key=lambda other: (abs(other.tran_date - line.tran_date), other.pk),
                )
        return found

    @transaction.atomic
    def match(self, *, pk, contra_pk, user) -> PostingResult:
        """Link the two sides of a transfer, put its reserved account on both, and post them."""
        pair = {line.pk: line for line in self._load([pk, contra_pk])}
        if len(pair) != 2:
            raise ValidationError("Choose two different transactions.")
        line, contra = pair[pk], pair[contra_pk]
        same_account = line.source_ac_id == contra.source_ac_id and not line.is_returned_cheque_with(contra)
        if same_account or abs(line.net_debit + contra.net_debit) >= 0.005:
            raise ValidationError("A contra has the opposite amount in another bank account.")
        if any(side.source_ac.posting_book not in JOURNALS for side in (line, contra)):
            raise ValidationError("A contra is between accounts of the JK and KS books.")
        name = transfer_account(line, contra)
        if not ChartOfAccount.objects.filter(account_name=name).exists():
            raise ValidationError(f"Add {name} to the Chart of Accounts first.")
        for side in (line, contra):
            if side.contra_id:
                raise ValidationError(f"{side.journal_tran_id} already has a contra.")
            if side.pk in self._entries and side.gl_account != name:
                raise ValidationError(f"{side.journal_tran_id} is already posted to {side.gl_account}; remove its entry first.")
        for side, other in ((line, contra), (contra, line)):
            side.contra = other
            side.gl_account = name
            side.use_alternate_posting_book = ""
            side.save(update_fields=["contra", "gl_account", "use_alternate_posting_book"])
        return self.post(choices={pk: (name, False)}, user=user)

    @staticmethod
    def _unlink(line, contra) -> None:
        contra.contra = line.contra = None
        contra.save(update_fields=["contra"])
        line.save(update_fields=["contra"])

    def _release_contra(self, line) -> None:
        """Remove the other side's entry and the link; that line is then open to post again."""
        if not line.contra_id:
            return
        contra = self._lines.get(line.contra_id) or line.contra
        if contra.pk not in self._entries:
            self._entries.update(entries_for([contra]))
        self._remove_entries(contra)
        self._unlink(line, contra)
