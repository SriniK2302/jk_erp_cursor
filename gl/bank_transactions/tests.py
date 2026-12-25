from datetime import date

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from config.models import ChartOfAccount, SalesLedgerSettings
from gl.journal.models import GlHeader, GlHeaderKs, GlLine, GlLineKs, TbTable, TbTableMonth
from gl.journal.posting import GlTbDeltaPosting

from gl.fiscal_years.models import FiscalYear
from sales.client_classifications.models import ClientClassification
from sales.clients.models import Client
from sales.invoices.models import InvRctMap, Receipt

from .models import BankPostingRule, BankTransactionSource, BankTransactionSourceOb, SourceBankCashAc
from .services.journal_posting import BankJournalPostingOrchestrator, entries_for
from .services.receipt_matching import ReceiptMatchOrchestrator
from .templatetags.indian_numbers import indian_amount


class AccountsForFyTests(TestCase):
    def test_lists_only_accounts_with_transaction_or_opening_balance_in_the_year(self):
        fy = FiscalYear(fy_no="FY26", start_date=date(2025, 4, 1), end_date=date(2026, 3, 31))
        ac = {
            n: SourceBankCashAc.objects.create(source_ac=n, fb_code="JK")
            for n in ("TRAN", "OTHER YEAR", "OB", "ZERO OB", "NOTHING")
        }
        for name, day in (("TRAN", date(2025, 4, 1)), ("TRAN", date(2026, 3, 31)), ("OTHER YEAR", date(2026, 4, 1))):
            BankTransactionSource.objects.create(source_ac=ac[name], tran_date=day, value_date=day, debit=1)
        BankTransactionSourceOb.objects.create(source_ac=ac["OB"], ym="M2504", ob_credit=5)
        BankTransactionSourceOb.objects.create(source_ac=ac["ZERO OB"], ym="M2504")

        self.assertEqual([a.source_ac for a in SourceBankCashAc.for_fy(fy)], ["OB", "TRAN"])


class IndianAmountTests(SimpleTestCase):
    def test_commas(self):
        for value, text in (
            (0, "0.00"), (999.999, "1,000.00"), (100000, "1,00,000.00"),
            (12345678.9, "1,23,45,678.90"), (-52748.74, "-52,748.74"), (-100, "-100.00"), (None, ""),
        ):
            self.assertEqual(indian_amount(value), text)


class PostJournalEntriesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with connection.schema_editor() as editor:  # a table the app does not manage
            editor.create_model(Receipt)
            editor.create_model(InvRctMap)
        cls.user = get_user_model().objects.create_user("poster", password="x")
        FiscalYear.objects.create(
            fy_no="FY26", start_date=date(2025, 4, 1), end_date=date(2026, 3, 31), created_by=cls.user
        )
        for code, name in (("1", "HDFC 111111"), ("2", "Srinivasan K, Current Account"), ("3", "Travelling Expenses"), ("4", "Software Expenses"), ("5", "ICICI 333333"), ("6", "MSJNk Inter Bank Transfer"), ("7", "MSJNK-KS Transfer"), ("8", "HDFC 222222"), ("9", "MSJNK, Current Account"), ("10", "HDFC 444444"), ("11", "KS IB Transfer")):
            ChartOfAccount.objects.create(
                account_code=code, account_name=name, plbs="BS", plbs_type="ASSET", created_by=cls.user
            )
        card = SourceBankCashAc.objects.create(source_ac="HDFC CC 111111", fb_code="JK", posting_book="JK")
        own = SourceBankCashAc.objects.create(source_ac="HDFC SB 222222", fb_code="JK", posting_book="KS")
        cls.card_line = cls.line(card, "501", credit=100.1)
        cls.refund = cls.line(card, "502", debit=40)
        cls.own_line = cls.line(own, "503", credit=70)

    @staticmethod
    def line(account, tran_id, narration=None, **amount):
        day = date(2025, 5, 2)
        return BankTransactionSource.objects.create(
            source_ac=account, tran_id=tran_id, tran_date=day, value_date=day, narration=narration or tran_id, **amount
        )

    def post(self, line, account, cross=False):
        result = BankJournalPostingOrchestrator().post(choices={line.pk: (account, cross)}, user=self.user)
        return result.posted, result.changed

    def legs(self, line, book="JK"):
        line = BankTransactionSource.objects.get(pk=line.pk)
        entry = entries_for([line])[line.pk].get(book)
        if entry is None:
            return None
        self.assertEqual(entry.fy, "FY26")
        return {item.account.account_name: str(item.amount) for item in entry.lines.all()}

    def assert_tb_is_ledger(self):
        ledger = {}
        for code, amount in GlLine.objects.values_list("account_id", "amount"):
            ledger[code] = ledger.get(code, 0) + amount
        self.assertEqual({r.account_code: r.amount for r in TbTable.objects.all() if r.amount}, {k: v for k, v in ledger.items() if v})
        self.assertFalse(TbTableMonth.objects.exists())  # up to FY26 there is only the annual TB

    def test_firm_account(self):
        self.assertEqual(self.post(self.card_line, "Travelling Expenses"), (1, 0))
        self.assertEqual(self.legs(self.card_line), {"Travelling Expenses": "100.10", "HDFC 111111": "-100.10"})
        self.post(self.refund, "Travelling Expenses")
        self.assertEqual(self.legs(self.refund), {"Travelling Expenses": "-40.00", "HDFC 111111": "40.00"})
        self.assert_tb_is_ledger()

    def test_personal_item_on_firm_card_goes_to_both_books(self):
        jk = {"Srinivasan K, Current Account": "100.10", "HDFC 111111": "-100.10"}
        self.post(self.card_line, "", cross=True)
        self.assertEqual((self.legs(self.card_line), self.legs(self.card_line, "KS")), (jk, None))
        self.assertEqual(self.post(self.card_line, "Travelling Expenses", cross=True), (1, 0))
        self.assertEqual(self.legs(self.card_line), jk)
        self.assertEqual(self.legs(self.card_line, "KS"), {"Travelling Expenses": "100.10", "MSJNK, Current Account": "-100.10"})
        self.assert_tb_is_ledger()
        self.post(self.card_line, "Travelling Expenses")
        self.assertIsNone(self.legs(self.card_line, "KS"))

    def test_personal_item_on_own_account_is_only_in_ks_book(self):
        self.post(self.own_line, "Travelling Expenses")
        self.assertIsNone(self.legs(self.own_line))
        self.assertEqual(self.legs(self.own_line, "KS"), {"Travelling Expenses": "70.00", "HDFC 222222": "-70.00"})
        self.assertFalse(TbTable.objects.exists())

    def test_firm_item_on_own_account_credits_owner(self):
        self.post(self.own_line, "Software Expenses", cross=True)
        self.assertEqual(self.legs(self.own_line), {"Software Expenses": "70.00", "Srinivasan K, Current Account": "-70.00"})
        self.assertEqual(self.legs(self.own_line, "KS"), {"MSJNK, Current Account": "70.00", "HDFC 222222": "-70.00"})
        self.assert_tb_is_ledger()

    def test_edit_keeps_one_entry_and_tb(self):
        self.post(self.card_line, "Travelling Expenses")
        self.assertEqual(self.post(self.card_line, "Software Expenses"), (0, 1))
        self.assertEqual(self.post(self.card_line, "Software Expenses"), (0, 0))
        self.assertEqual(self.legs(self.card_line), {"Software Expenses": "100.10", "HDFC 111111": "-100.10"})
        self.assert_tb_is_ledger()
        self.post(self.card_line, "Software Expenses", cross=True)
        self.assertEqual(self.legs(self.card_line), {"Srinivasan K, Current Account": "100.10", "HDFC 111111": "-100.10"})
        self.assertEqual(GlHeader.objects.count(), 1)
        self.assert_tb_is_ledger()

    def test_remove(self):
        self.post(self.card_line, "Travelling Expenses")
        self.assertEqual(BankJournalPostingOrchestrator().remove(pks=[self.card_line.pk]), 1)
        self.assertFalse(GlHeader.objects.exists() or GlLine.objects.exists())
        self.assert_tb_is_ledger()

    def test_refused_and_nothing_saved(self):
        for line, account, cross in (
            (self.card_line, "", False),
            (self.card_line, "Not there", False),
            (self.card_line, "HDFC 111111", False),
            (self.own_line, "", False),
            (self.own_line, "", True),
            (self.card_line, "MSJNK-KS Transfer", True),
            (self.own_line, "Srinivasan K, Current Account", True),
        ):
            with self.assertRaises(ValidationError):
                BankJournalPostingOrchestrator().post(
                    choices={self.refund.pk: ("Travelling Expenses", False), line.pk: (account, cross)}, user=self.user
                )
        self.assertFalse(GlHeader.objects.exists())

    def test_receipt_entry_is_locked(self):
        self.post(self.refund, "Travelling Expenses")
        GlLine.objects.update(client_id=9)
        with self.assertRaises(ValidationError):
            self.post(self.refund, "Software Expenses")
        with self.assertRaises(ValidationError):
            BankJournalPostingOrchestrator().remove(pks=[self.refund.pk])

    def client_line(self):
        """A receipt in the firm's bank account, two clients, and the control account."""
        control = ChartOfAccount.objects.create(
            account_code="20", account_name="Receivable", plbs="BS", plbs_type="ASSET", created_by=self.user
        )
        SalesLedgerSettings.objects.update_or_create(pk=1, defaults={"sales_ledger_control_account": control})
        group = ClientClassification.objects.create(classification_name="Test", created_by=self.user)
        for name, code in (("Alpha", "ALPH"), ("Beta", "BETA")):
            Client.objects.create(
                client_name=name, client_short_name=name, client_code=code, classification=group, created_by=self.user
            )
        bank = SourceBankCashAc.objects.create(source_ac="ICICI CA 333333", fb_code="JK", posting_book="JK")
        return self.line(bank, "900", debit=81000.1)

    def post_client(self, line, client, account="", cross=False):
        return BankJournalPostingOrchestrator().post(
            choices={line.pk: (account, cross)}, clients={line.pk: client}, user=self.user
        )

    def test_client_receipt_goes_to_control_account_and_receipts(self):
        line = self.client_line()
        old = Receipt.objects.create(
            rct_ref="ALF 20250502", rct_date=date(2025, 5, 1), rct_amt=1, fee_amt=1, rct_type="Fee", rct_fy="FY26",
            client_id="ALPH",
        )
        self.post(line, "Travelling Expenses")  # wrong account first, then the client
        self.assertEqual(self.post_client(line, "Alpha").receipts, 1)

        receipt = Receipt.objects.get(bank_line=line)
        self.assertEqual(
            (receipt.rct_ref, str(receipt.rct_amt), receipt.client_id, receipt.rct_fy),
            ("ALF 20250502-2", "81000.10", "ALPH", "FY26"),
        )
        self.assertEqual(self.balance("Receivable"), -receipt.rct_amt)
        self.assertEqual(self.balance("Travelling Expenses"), 0)
        client = Client.objects.get(client_code="ALPH")
        self.assertEqual(
            list(GlLine.objects.order_by("line_no").values_list("account__account_name", "client_id")),
            [("ICICI 333333", None), ("Receivable", client.pk)],
        )
        self.assert_tb_is_ledger()

        for again in (lambda: self.post_client(line, "Beta"), lambda: self.post(line, "Travelling Expenses")):
            with self.assertRaises(ValidationError):
                again()
        Receipt.objects.filter(pk=receipt.pk).update(rct_applied=5)  # matched with an invoice
        with self.assertRaises(ValidationError):
            BankJournalPostingOrchestrator().remove(pks=[line.pk])
        self.assertTrue(GlHeader.objects.exists())
        Receipt.objects.filter(pk=receipt.pk).update(rct_applied=0)
        BankJournalPostingOrchestrator().remove(pks=[line.pk])
        self.assertEqual(list(Receipt.objects.all()), [old])
        self.assertFalse(GlHeader.objects.exists())
        self.assert_tb_is_ledger()

    def receipt(self, ref, client="ALPH", kind="Fee", day=date(2025, 5, 2), amount="81000.10"):
        return Receipt.objects.create(
            rct_ref=ref, rct_date=day, rct_amt=amount, fee_amt=amount, rct_type=kind, rct_fy="FY26", client_id=client
        )

    def test_match_with_receipts_screen(self):
        line = self.client_line()
        SourceBankCashAc.objects.filter(source_ac="HDFC CC 111111").update(account_type="CC")
        fee, twin = self.receipt("ALPH 1"), self.receipt("BETA 1", "BETA")
        late = self.receipt("ALPH 2", day=date(2025, 5, 8))
        expense = self.receipt("ALPH 3", kind="Exp")
        self.client.force_login(self.user)
        url = reverse("bank_transactions_match_receipts") + f"?fy={FiscalYear.objects.get().pk}&show=all"

        def send(action="match", receipt=""):
            return self.client.post(url, {"action": action, "line": line.pk, f"receipt_{line.pk}": receipt}, follow=True)

        page = self.client.get(url)
        (row,) = page.context["rows"]  # the card's refund and the KS account are left out
        self.assertEqual(([r.pk for r in row["candidates"]], row["chosen"]), ([fee.pk, twin.pk], None))  # two fit: no choice made
        self.assertEqual(page.context["without_bank"], [late])
        for bad in ("", late.pk, expense.pk):
            self.assertContains(send(receipt=bad), "Nothing was saved.")
        self.assertFalse(Receipt.objects.exclude(bank_line=None).exists())
        twin.delete()
        self.assertEqual(self.client.get(url).context["rows"][0]["chosen"], fee.pk)
        self.assertFalse(GlHeader.objects.exists())

        page = send(receipt=fee.pk)
        self.assertContains(page, "1 bank transactions matched")
        self.assertEqual([(label, n) for _, label, n in page.context["tiles"]][:2], [("Matched", 1), ("To match", 0)])
        self.assertEqual(Receipt.objects.get(bank_line=line), fee)
        self.assertContains(send(receipt=fee.pk), "matched already")
        self.assertContains(send("unmatch"), "1 matches taken off")
        self.assertFalse(Receipt.objects.exclude(bank_line=None).exists())

    def test_posting_steps(self):
        line = self.client_line()  # money in, with a receipt
        icici = line.source_ac
        fee = self.receipt("ALPH 1")
        fee.link_bank_line(line)
        paid, charge = self.line(icici, "901", self.TO_HDFC, credit=900), self.line(icici, "902", credit=5)
        self.line(self.own_line.source_ac, "801", debit=900), self.line(self.own_line.source_ac, "802", credit=81000.1)
        # an entry of the earlier way: on the client's own account instead of the control account
        client = Client.objects.get(client_code="ALPH")
        old = GlHeader.objects.create(
            tran_date=line.tran_date, tran_id="BT 900", source="Bank", fy="FY26", status="fresh", created_by=self.user
        )
        for no, (code, amount, who) in enumerate((("5", "81000.10", None), ("3", "-81000.10", client.pk)), 1):
            GlLine.objects.create(header=old, line_no=no, account_id=code, amount=amount, client_id=who)
        self.client.force_login(self.user)
        base = reverse("bank_transactions_post_journal_entries") + "?source_ac=ICICI+CA+333333&month=2025-05"

        def shown(step, show="to_post"):
            page = self.client.get(f"{base}&step={step}&show={show}")
            counts = [count for _, _, count in page.context["step_tiles"][1:]]
            return [row["line"].pk for row in page.context["page"]], counts

        counts = [1, 1, 2]  # the possible contra is in Others too; a receipt never is a contra
        self.assertEqual(shown("contra"), ([paid.pk], counts))
        self.assertEqual(shown("receipts"), ([line.pk], counts))
        self.assertEqual(shown("others"), ([paid.pk, charge.pk], counts))
        self.assertContains(self.client.get(base + "&step=receipts"), "Old entry: Post moves it to Receivable")
        self.assertContains(self.client.get(base + "&step=others"), "Possible contra")
        # the old entry is still open work, so it is not marked as posted
        self.assertEqual(shown(""), ([line.pk, paid.pk, charge.pk], counts))
        self.assertNotContains(self.client.get(base + "&show=all"), "✓ Posted")

        BankTransactionSource.objects.filter(pk=charge.pk).update(credit=81, narration=self.TO_HDFC)
        self.line(self.own_line.source_ac, "803", debit=81)  # now two lines have a possible contra
        self.assertEqual(shown("contra")[0], [paid.pk, charge.pk])
        back = f"{base}&show=to_post&step=others"
        link = f"step=contra&amp;show=to_post&amp;line={charge.pk}&amp;from=others"
        self.assertContains(self.client.get(back), link)
        one = f"{base}&step=contra&show=to_post&line={charge.pk}&from=others"
        (row,) = self.client.get(one).context["page"]  # only the clicked one, with its own matches
        self.assertEqual((row["line"], row["ticked"], [c.tran_id for c in row["contras"]]), (charge, True, ["803"]))
        self.client.post(one, {"action": "match", "line": charge.pk, "contra": row["contras"][0].pk})
        self.assertEqual(shown("others")[0], [paid.pk])
        BankJournalPostingOrchestrator().remove(pks=[charge.pk])
        BankTransactionSource.objects.filter(tran_id="803").delete()

        def press(action, step="receipts"):
            page = self.client.get(f"{base}&step={step}")
            hidden = {f"client_{line.pk}": "Alpha"}
            self.assertContains(page, f'name="client_{line.pk}" value="Alpha"')
            return self.client.post(f"{base}&step={step}", {"action": action, "line": line.pk} | hidden, follow=True)

        self.assertContains(press("remove"), "1 journal entries removed")
        self.assertContains(press("post"), "1 journal entries posted")
        self.assertEqual(shown("receipts"), ([], [1, 0, 2]))
        self.assertEqual(shown("receipts", "posted")[0], [line.pk])
        self.assertEqual(self.legs(line), {"ICICI 333333": "81000.10", "Receivable": "-81000.10"})
        self.assertEqual(Receipt.objects.get(), fee)

    def test_client_name_in_narration_chooses_the_receipt(self):
        first = self.client_line()
        second = self.line(first.source_ac, "901", debit=81000.1)
        alpha, beta = self.receipt("ALPH 1"), self.receipt("BETA 1", "BETA")
        Client.objects.filter(client_code="ALPH").update(client_short_name="Alpha Screws")

        def chosen(*narrations):
            for line, text in zip((first, second), narrations):
                BankTransactionSource.objects.filter(pk=line.pk).update(narration=text)
            rows = ReceiptMatchOrchestrator().screen(fy_param=None, show="all")["rows"]
            return {row["line"].pk: row["chosen"] for row in rows if row["candidates"]}

        self.assertEqual(chosen("CLG/1", "CLG/2"), {first.pk: None, second.pk: None})
        # the name gives one, and the other transaction takes the one receipt left on its date
        self.assertEqual(chosen("CLG/1", "CLG/ALPHASCREWS/9"), {first.pk: beta.pk, second.pk: alpha.pk})
        self.assertEqual(chosen("ALPHA SCREWS 1", "ALPHA-SCREWS 2"), {first.pk: None, second.pk: None})

    def test_posting_a_matched_line_uses_its_receipt(self):
        line = self.client_line()
        fee = self.receipt("ALPH 1")
        fee.link_bank_line(line)
        for wrong in (lambda: self.post_client(line, "Beta"), lambda: self.post(line, "Travelling Expenses")):
            with self.assertRaisesMessage(ValidationError, "matched with receipt ALPH 1"):
                wrong()
        self.assertEqual(self.post_client(line, "Alpha").receipts, 0)
        self.assertEqual(self.balance("Receivable"), -Receipt.objects.get().rct_amt)
        BankJournalPostingOrchestrator().remove(pks=[line.pk])
        self.assertEqual(Receipt.objects.get(bank_line=line), fee)  # it was there before the entry, so it stays
        self.assertFalse(GlHeader.objects.exists())
        self.post_client(line, "Alpha")
        self.assertEqual(Receipt.objects.count(), 1)

    def test_post_moves_an_old_receipt_entry_to_the_control_account(self):
        line = self.client_line()
        fee = self.receipt("ALPH 1")
        fee.link_bank_line(line)
        client = Client.objects.get(client_code="ALPH")
        old = GlHeader.objects.create(
            tran_date=line.tran_date, tran_id="BT 900", source="Bank", fy="FY26", status="fresh", created_by=self.user
        )
        for no, (code, amount) in enumerate((("5", "81000.10"), ("3", "-81000.10")), 1):  # the client on both sides
            GlLine.objects.create(header=old, line_no=no, account_id=code, amount=amount, client_id=client.pk)
        GlHeader.objects.filter(pk=old.pk).update(status="authorised")
        old.refresh_from_db()
        GlTbDeltaPosting().execute(header=old)
        for wrong in (lambda: self.post(line, "Travelling Expenses"), lambda: self.post_client(line, "Beta")):
            with self.assertRaisesMessage(ValidationError, "matched with receipt ALPH 1"):
                wrong()

        self.client.force_login(self.user)
        url = reverse("bank_transactions_post_journal_entries") + "?source_ac=ICICI+CA+333333&month=2025-05&step=receipts"
        self.assertContains(self.client.get(url), f'name="client_{line.pk}" value="Alpha"')
        self.client.post(url, {"action": "post", "line": line.pk, f"client_{line.pk}": "Alpha"})
        self.assertEqual(
            list(GlLine.objects.order_by("line_no").values_list("account__account_name", "client_id")),
            [("ICICI 333333", None), ("Receivable", client.pk)],
        )
        self.assertEqual(Receipt.objects.get(), fee)
        self.assert_tb_is_ledger()
        with self.assertRaisesMessage(ValidationError, "remove its entry first"):
            self.post_client(line, "Alpha")

    def test_tds_moves_from_the_client_account_to_the_control_account(self):
        self.client_line()  # makes the clients and the control account
        client = Client.objects.get(client_code="ALPH")

        def journal(number, day, legs, map_tds=()):
            receipt = self.receipt(f"ALPH {number}")
            for tds in map_tds:
                InvRctMap.objects.create(receipt=receipt, tds=tds)
            header = GlHeader.objects.create(
                tran_date=day, tran_id=f"Journal TDS {number}", source="Journal", fy="FY26", status="fresh",
                narration=f"TDS on ALPH {number}", created_by=self.user,
            )
            for no, (code, amount, client_id) in enumerate(legs, 1):
                GlLine.objects.create(header=header, line_no=no, account_id=code, amount=amount, client_id=client_id)
            GlHeader.objects.filter(pk=header.pk).update(status="authorised")
            header.refresh_from_db()
            GlTbDeltaPosting().execute(header=header)
            return header

        may = journal(1, date(2025, 5, 2), [("3", "900", None), ("4", "100.50", None), ("8", "-1000.50", client.pk)], ("1000", "0.50", None))
        june = journal(2, date(2025, 6, 2), [("3", "50", None), ("8", "-50", client.pk)], ("49",))
        no_client = journal(3, date(2025, 7, 2), [("3", "10", None), ("8", "-10", None)])
        self.client.force_login(self.user)
        url = reverse("bank_transactions_post_tds") + "?month="
        self.assertContains(self.client.get(url), "Select a month.")
        page = self.client.get(url + "2025-05")
        self.assertEqual([(row["header"], row["client"]) for row in page.context["rows"]], [(may, "Alpha")])
        self.assertContains(self.client.get(url + "all"), "3 entries, Cr 1,060.50; TDS in map 1,049.50")
        bank_page = reverse("bank_transactions_post_journal_entries") + "?month=2025-05"
        self.assertContains(self.client.get(bank_page), "4 TDS 1")

        self.assertContains(self.client.post(url + "2025-05", follow=True), "Tick at least one TDS entry")
        both = self.client.post(url + "all", {"entry": [may.pk, no_client.pk]}, follow=True)
        self.assertContains(both, "Journal TDS 3: it needs one credit line with a client")
        differs = "TDS in inv_rct_map is 49.00, in GL 50.00."
        self.assertContains(self.client.get(url + "2025-06"), f"Cannot post: {differs}")
        self.assertNotContains(self.client.get(url + "2025-06"), 'name="entry" value')
        self.assertContains(self.client.post(url + "all", {"entry": [may.pk, june.pk]}, follow=True), f"Journal TDS 2: {differs}")
        self.assertEqual(self.balance("Receivable"), 0)  # all or none

        done = self.client.post(url + "2025-05", {"entry": may.pk}, follow=True)
        self.assertContains(done, "1 TDS entries posted, Cr 1,000.50.")
        self.assertEqual(
            [(i.account.account_name, str(i.amount), i.client_id) for i in may.lines.order_by("line_no")],
            [("Travelling Expenses", "900.00", None), ("Software Expenses", "100.50", None), ("Receivable", "-1000.50", client.pk)],
        )
        self.assertEqual(june.lines.get(amount__lt=0).account_id, "8")
        self.assert_tb_is_ledger()
        self.assertContains(self.client.get(url + "2025-05&show=posted"), "✓ Posted")
        self.assertContains(self.client.get(bank_page), "4 TDS 0")

        # TDS mapped to the receipt after its journal was posted: only the difference is posted, once
        InvRctMap.objects.update(tds=None)
        InvRctMap.objects.create(receipt=Receipt.objects.get(rct_ref="ALPH 2"), tds=50)
        self.client.post(url + "all", {"entry": june.pk})
        InvRctMap.objects.create(receipt=Receipt.objects.get(rct_ref="ALPH 2"), tds=30)
        page = self.client.get(url + "2025-06")
        self.assertContains(page, "Difference: map 80.00, in GL 50.00")
        self.assertContains(page, "1 entries, Cr 30.00; TDS in map 80.00")
        done = self.client.post(url + "2025-06", {"entry": june.pk}, follow=True)
        self.assertContains(done, "1 TDS entries posted, Cr 30.00.")
        self.assertContains(done, "No TDS entries to show.")
        new = GlHeader.objects.get(tran_id="Journal TDS 4")
        self.assertEqual((new.tran_date, new.narration, new.fy), (june.tran_date, june.narration, "FY26"))
        self.assertEqual(
            [(i.account_id, str(i.amount), i.client_id) for i in new.lines.order_by("line_no")],
            [("3", "30.00", None), (june.lines.get(amount__lt=0).account_id, "-30.00", client.pk)],
        )
        self.assert_tb_is_ledger()
        self.assertContains(self.client.post(url + "2025-06", {"entry": june.pk}, follow=True), "0 TDS entries posted")
        self.assertContains(self.client.get(url + "all&show=posted"), "Cannot post: TDS in inv_rct_map is 0.00, in GL 1,000.50.")

    def test_client_receipt_refused(self):
        line = self.client_line()
        for bad, client, account, cross in (
            (line, "Gamma", "", False),
            (line, "Alpha", "Travelling Expenses", False),
            (line, "Alpha", "", True),
            (line, "", "Receivable", False),
            (self.card_line, "Alpha", "", False),
            (self.own_line, "Alpha", "", False),
        ):
            with self.assertRaises(ValidationError):
                self.post_client(bad, client, account, cross)
        self.assertFalse(GlHeader.objects.exists() or Receipt.objects.exists())

    def test_client_on_screen(self):
        line = self.client_line()
        self.client.force_login(self.user)
        url = reverse("bank_transactions_post_journal_entries") + "?source_ac=ICICI+CA+333333&month=2025-05"
        data = {"line": line.pk, f"client_{line.pk}": "Alpha", f"account_{line.pk}": "Receivable"}
        filled = self.client.post(url, data | {"action": "fill", "row": line.pk})
        self.assertContains(filled, 'value="Alpha" list="clients"')
        self.assertRedirects(self.client.post(url, data | {"action": "post"}), url)
        posted = self.client.get(url + "&show=posted")
        self.assertContains(posted, "Receipt ALPH 20250502")
        self.assertContains(posted, '<td class="post-table__text">Alpha</td>')
        self.client.post(url, {"action": "remove", "line": line.pk})
        self.assertFalse(Receipt.objects.exists())

    def test_screen_posts_and_lists(self):
        self.client.force_login(self.user)
        url = reverse("bank_transactions_post_journal_entries") + "?source_ac=HDFC+CC+111111&month=2025-05"
        pk = self.card_line.pk
        bad = self.client.post(url, {"action": "post", "line": pk, f"account_{pk}": "Travel"})
        self.assertContains(bad, "Travel is not in the Chart of Accounts.")
        self.assertRedirects(self.client.post(url, {"action": "post", "line": pk, f"account_{pk}": "Travelling Expenses"}), url)
        self.assertNotContains(self.client.get(url), "BT 501")
        self.assertContains(self.client.get(url + "&show=posted"), "Dr Travelling Expenses")

    def test_rule_book_fills_unposted_lines_only(self):
        software = ChartOfAccount.objects.get(account_name="Software Expenses")
        travel = ChartOfAccount.objects.get(account_name="Travelling Expenses")
        card, own = self.card_line.source_ac, self.own_line.source_ac
        card.account_type = "CC"
        card.save()
        lines = {
            text: self.line(card, str(600 + n), credit=5)
            for n, text in enumerate(("SWIGGY LIMITED", "Swiggy Insta mart", "M2510 X", "OTHER", "NET(cid:1)FLIX", "TIE AAAA BBBB", "SWIGGY POSTED"))
        }
        for text, line in lines.items():
            BankTransactionSource.objects.filter(pk=line.pk).update(narration=text, gl_account="Kept" if text == "OTHER" else None)
        self.post(lines["SWIGGY POSTED"], "Software Expenses")
        rule = BankPostingRule.objects.create
        rule(applies_to="CARD", narration_text="swiggy", account=travel)
        rule(applies_to="CARD", narration_text="INSTAMART")
        rule(applies_to="CARD", narration_text="M#### X", account=software)
        rule(applies_to="CARD", narration_text="NETFLIX", cross_posting=True)
        rule(applies_to="CARD", narration_text="AAAA", account=travel)
        rule(applies_to="CARD", narration_text="BBBB", account=software)
        rule(applies_to="OWN", narration_text="#03", account=software, cross_posting=True)

        def fill(account, typed=None):
            pks = BankTransactionSource.objects.filter(source_ac=account).values_list("pk", flat=True)
            return BankJournalPostingOrchestrator().fill_accounts(pks=pks, typed=typed)

        self.assertEqual(fill(card), (3, 4))
        self.assertEqual(fill(card), (0, 4))
        self.assertEqual(fill(own), (1, 0))

        def filled(line):
            line.refresh_from_db()
            return line.gl_account, line.is_cross_posted

        self.assertEqual(
            {text: filled(line) for text, line in lines.items()},
            {
                "SWIGGY LIMITED": ("Travelling Expenses", False),
                "Swiggy Insta mart": (None, False),
                "M2510 X": ("Software Expenses", False),
                "OTHER": ("Kept", False),
                "NET(cid:1)FLIX": (None, True),
                "TIE AAAA BBBB": (None, False),
                "SWIGGY POSTED": ("Software Expenses", False),
            },
        )
        self.assertEqual(filled(self.own_line), ("Software Expenses", True))
        # the user's own choices stay; a cleared account takes its rule again; posted lines are not touched
        chosen, posted = lines["SWIGGY LIMITED"], lines["SWIGGY POSTED"]
        typed = {chosen.pk: ("Software Expenses", False), posted.pk: ("Travelling Expenses", False)}
        self.assertEqual(fill(card, typed=typed), (1, 4))
        self.assertEqual(fill(card), (0, 4))
        self.assertEqual((filled(chosen), filled(posted)), (("Software Expenses", False),) * 2)
        self.assertEqual(fill(card, typed={chosen.pk: ("", False)}), (1, 4))
        self.assertEqual(filled(chosen), ("Travelling Expenses", False))
        # a rule gets its account later: lines already ticked Cross by it take the account; a tick of the user stays
        BankPostingRule.objects.filter(narration_text="NETFLIX").update(account=software)
        self.assertEqual(fill(card, typed={chosen.pk: ("", True)}), (2, 4))
        self.assertEqual(filled(lines["NET(cid:1)FLIX"]), ("Software Expenses", True))
        self.assertEqual(filled(chosen), (None, True))
        self.assertEqual(GlHeader.objects.count(), 1)

    def test_interest_rule_is_shown_on_selecting_the_account(self):
        own = self.own_line.source_ac
        for text in ("INTEREST", "Int."):
            BankPostingRule.objects.create(applies_to="OWN", narration_text=text, account_id="3", debit_only=True)
        hits = [
            self.line(own, "1", "INTERESTPAIDTILL30-JUN-2025", debit=787),
            self.line(own, "2", "613400000001:Int.Pd:30-06-2025", debit=5),
        ]
        self.line(own, "3", "LOAN INTEREST", credit=9), self.line(own, "4", "PRINT.SHOP REFUND", debit=9)
        self.client.force_login(self.user)
        url = reverse("bank_transactions_post_journal_entries") + "?source_ac=HDFC+SB+222222&month=2025-05"
        page = self.client.get(url).context["page"]
        self.assertEqual([row["line"] for row in page if row["account"] == "Travelling Expenses"], hits)
        self.assertFalse(BankTransactionSource.objects.exclude(gl_account=None).exists())  # shown, not saved

    def test_reference_numbers_from_narration_and_reference(self):
        line = BankTransactionSource(narration="IB BILLPAY 000123456789", reference="MB9876543210")
        self.assertEqual(line.reference_numbers, {"23456789", "76543210"})
        self.assertEqual(BankTransactionSource(reference="000000000000000").reference_numbers, set())

    def test_travel_in_the_remark_beats_longer_words(self):
        accounts = {a.account_name: a for a in ChartOfAccount.objects.all()}
        food, travel = accounts["Software Expenses"], accounts["Travelling Expenses"]
        for text, account, first in (("BREAKFAST", food, False), ("LUNCH", food, False), ("#TAXI", food, False), ("TRAVEL", travel, True)):
            BankPostingRule.objects.create(applies_to="OWN", narration_text=text, account=account, comes_first=first)
        book = BankPostingRule.book()

        def found(narration):
            return BankPostingRule.find(book, self.line(self.own_line.source_ac, "9", narration, credit=5)).account

        self.assertEqual(found("UPI-CAFE-A@B-123-LUNCH"), food)
        self.assertEqual(found("UPI-CAFE-A@B-123-LUNCH IN TRAVEL"), travel)
        self.assertEqual(found("UPI-CAFE-A@B-123-BREAKFAST ON TRAVEL"), travel)
        self.assertEqual(found("UPI-ABC TRAVELS-A@B-123-TAXI"), food)  # TRAVEL is only in the name

    def test_rule_from_an_amount(self):
        accounts = {a.account_name: a for a in ChartOfAccount.objects.all()}
        small, large = accounts["Software Expenses"], accounts["Travelling Expenses"]
        BankPostingRule.objects.create(applies_to="OWN", narration_text="SHOW", account=small, cross_posting=True)
        BankPostingRule.objects.create(applies_to="OWN", narration_text="SHOW", account=large, amount_from=1000)
        book = BankPostingRule.book()
        for amount, account in ((999.99, small), (1000, large), (2500.1, large)):
            line = self.line(self.own_line.source_ac, str(amount), "THE SHOW", credit=amount)
            self.assertEqual(BankPostingRule.find(book, line).account, account)

    def test_rule_screens(self):
        self.client.force_login(self.user)
        new = reverse("bank_transactions_posting_rule_create")
        data = {"applies_to": "CARD", "narration_text": "SWIGGY", "account": "3"}
        for short in ("S-W", "In."):
            self.assertContains(self.client.post(new, data | {"narration_text": short}), "at least 4 letters")
        own = {"applies_to": "OWN", "account": "", "cross_posting": "on"}
        self.assertContains(self.client.post(new, data | own), "Choose the MSJNK account")
        self.assertRedirects(self.client.post(new, data), reverse("bank_transactions_posting_rules"))
        self.assertContains(self.client.post(new, data), "already exists")
        self.assertRedirects(self.client.post(new, data | {"amount_from": "1000"}), reverse("bank_transactions_posting_rules"))
        self.assertContains(self.client.get(reverse("bank_transactions_posting_rules")), "1,000.00 or more")
        BankPostingRule.objects.filter(amount_from=1000).delete()
        self.assertContains(self.client.get(reverse("bank_transactions_posting_rules")), "Travelling Expenses")
        pk = BankPostingRule.objects.get().pk
        self.assertContains(self.client.get(reverse("bank_transactions_posting_rule_edit", args=[pk])), '<option value="3" selected>')
        self.client.post(reverse("bank_transactions_posting_rules"), {"action": "delete", "pk": pk})
        self.assertFalse(BankPostingRule.objects.exists())

    TO_HDFC = "NEFT/HDFC/OWN AC"  # the narration of a transfer to our own HDFC account

    def transfer_lines(self):
        icici = SourceBankCashAc.objects.create(source_ac="ICICI CA 333333", fb_code="JK", posting_book="JK")
        paid = self.line(icici, "700", self.TO_HDFC, credit=900)
        return icici, paid

    def balance(self, name):
        return sum(GlLine.objects.filter(account__account_name=name).values_list("amount", flat=True))

    def test_interunit_posts_contra_in_other_firm_account(self):
        icici, paid = self.transfer_lines()
        received = self.line(self.card_line.source_ac, "701", debit=900)
        self.line(self.own_line.source_ac, "702", debit=900)
        self.post(paid, "MSJNk Inter Bank Transfer")
        self.assertEqual(self.legs(paid), {"MSJNk Inter Bank Transfer": "900.00", "ICICI 333333": "-900.00"})
        self.assertEqual(self.legs(received), {"MSJNk Inter Bank Transfer": "-900.00", "HDFC 111111": "900.00"})
        paid.refresh_from_db(), received.refresh_from_db()
        self.assertEqual((paid.contra, received.contra), (received, paid))
        self.assertEqual(self.balance("MSJNk Inter Bank Transfer"), 0)
        self.assert_tb_is_ledger()

        def narrations(line):
            header = entries_for([line])[line.pk]["JK"]
            return {header.narration, *header.lines.values_list("line_description", flat=True)}

        text = "Transfer from ICICI CA 333333 to HDFC CC 111111, contra BT {} of 02-05-2025. Bank narration: {}"
        self.assertEqual(narrations(paid), {text.format(701, self.TO_HDFC)})
        self.assertEqual(narrations(received), {text.format(700, 701)})
        # editing one side away removes the other; removing takes both
        self.post(received, "Travelling Expenses")
        self.assertEqual(narrations(received), {"701"})
        self.assertEqual(entries_for([paid]), {})
        self.assert_tb_is_ledger()
        self.post(received, "MSJNk Inter Bank Transfer")
        self.assertEqual(BankJournalPostingOrchestrator().remove(pks=[paid.pk, received.pk]), 2)
        self.assertFalse(GlHeader.objects.exists())
        self.assert_tb_is_ledger()

    def test_transfer_within_the_ks_book(self):
        other = SourceBankCashAc.objects.create(source_ac="HDFC SB 444444", fb_code="JK", posting_book="KS")
        paid = self.line(self.own_line.source_ac, "700", self.TO_HDFC, credit=900)
        received = self.line(other, "701", debit=900)
        BankJournalPostingOrchestrator().match(pk=paid.pk, contra_pk=received.pk, user=self.user)
        self.assertEqual(self.legs(paid, "KS"), {"KS IB Transfer": "900.00", "HDFC 222222": "-900.00"})
        self.assertEqual(self.legs(received, "KS"), {"KS IB Transfer": "-900.00", "HDFC 444444": "900.00"})

    def test_owner_transfer_posts_contra_against_owner(self):
        icici, paid = self.transfer_lines()
        received = self.line(self.own_line.source_ac, "701", debit=900)
        self.post(paid, "MSJNK-KS Transfer")
        self.assertEqual(self.legs(paid), {"MSJNK-KS Transfer": "900.00", "ICICI 333333": "-900.00"})
        self.assertEqual(self.legs(received, "KS"), {"MSJNK-KS Transfer": "-900.00", "HDFC 222222": "900.00"})
        self.assertIsNone(self.legs(received))
        self.assertEqual(self.post(paid, "MSJNK-KS Transfer"), (0, 0))
        self.assertEqual((GlHeader.objects.count(), GlHeaderKs.objects.count()), (1, 1))
        self.assertEqual(BankJournalPostingOrchestrator().remove(pks=[received.pk]), 2)
        self.assertFalse(GlHeader.objects.exists() or GlHeaderKs.objects.exists() or GlLineKs.objects.exists())

    def test_both_sides_ticked_together_post_once(self):
        icici, paid = self.transfer_lines()
        received = self.line(self.own_line.source_ac, "701", debit=900)
        result = BankJournalPostingOrchestrator().post(
            choices={paid.pk: ("MSJNK-KS Transfer", False), received.pk: ("MSJNK-KS Transfer", False)}, user=self.user
        )
        self.assertEqual((result.contras, result.without_contra), (1, 0))
        self.assertEqual((GlHeader.objects.count(), GlHeaderKs.objects.count()), (1, 1))
        self.assert_tb_is_ledger()

    def test_contra_missing_or_in_two_accounts_is_left_to_user(self):
        icici, paid = self.transfer_lines()
        orchestrator = BankJournalPostingOrchestrator()
        choice = {paid.pk: ("MSJNK-KS Transfer", False)}
        self.assertEqual(orchestrator.post(choices=choice, user=self.user).without_contra, 1)
        other = SourceBankCashAc.objects.create(source_ac="HDFC SB 444444", fb_code="JK", posting_book="KS")
        one, two = self.line(self.own_line.source_ac, "701", debit=900), self.line(other, "702", debit=900)
        self.assertEqual(orchestrator.post(choices=choice, user=self.user).without_contra, 1)
        self.post(two, "MSJNK-KS Transfer")
        paid.refresh_from_db()
        self.assertEqual(paid.contra, two)
        self.assertEqual(entries_for([one]), {})
        self.assertEqual((GlHeader.objects.count(), GlHeaderKs.objects.count()), (1, 1))

    def test_search_for_contra_then_match_then_post(self):
        icici, paid = self.transfer_lines()
        lonely = self.line(icici, "703", credit=55)
        charge = self.line(icici, "704", credit=77)
        BankTransactionSource.objects.filter(pk=charge.pk).update(gl_account="Travelling Expenses")
        own = self.own_line.source_ac
        received, same_day, card = self.line(own, "801", debit=900), self.line(own, "802", debit=77), self.card_line.source_ac
        later, too_late = self.line(card, "803", debit=900), self.line(card, "804", debit=900)
        BankTransactionSource.objects.filter(pk=later.pk).update(tran_date=date(2025, 5, 5))
        BankTransactionSource.objects.filter(pk=too_late.pk).update(tran_date=date(2025, 5, 13))
        self.client.force_login(self.user)
        base = reverse("bank_transactions_post_journal_entries") + "?source_ac=ICICI+CA+333333&month=2025-05"
        url = base + "&step=contra"
        page = self.client.get(url)
        self.assertEqual(
            {row["line"].pk: [c.pk for c in row["contras"]] for row in page.context["page"]},
            {paid.pk: [received.pk, later.pk]},  # the charge has the same amount as a receipt, but is no transfer
        )
        (row,) = page.context["page"]  # both sides show the account that Match posts to
        self.assertEqual([c.posts_to for c in row["contras"]], ["MSJNK-KS Transfer", "MSJNk Inter Bank Transfer"])
        self.assertContains(page, "MSJNK-KS Transfer or MSJNk Inter Bank Transfer")
        self.assertFalse(GlHeader.objects.exists())

        def match(line, *contras):
            return self.client.post(url, {"action": "match", "line": line.pk, "contra": [c.pk for c in contras]})

        for contras in ((), (received, later)):
            self.assertContains(match(paid, *contras), "Tick one transaction and one contra")
        self.assertContains(match(lonely, later), "opposite amount")
        self.assertFalse(GlHeader.objects.exists())

        # the user's choice wins over the nearest date, and one Match posts both sides
        self.assertRedirects(match(paid, later), url)
        paid.refresh_from_db(), later.refresh_from_db()
        self.assertEqual((paid.contra, later.contra), (later, paid))
        self.assertEqual(self.legs(paid), {"MSJNk Inter Bank Transfer": "900.00", "ICICI 333333": "-900.00"})
        self.assertEqual(self.legs(later), {"MSJNk Inter Bank Transfer": "-900.00", "HDFC 111111": "900.00"})
        self.assertEqual(self.balance("MSJNk Inter Bank Transfer"), 0)
        self.assertNotIn(paid.pk, [row["line"].pk for row in self.client.get(url).context["page"]])
        self.assertContains(match(received, paid), "BT 700 already has a contra")
        self.assertEqual(BankJournalPostingOrchestrator().remove(pks=[later.pk]), 2)

        match(paid, received)
        self.assertContains(self.client.get(base + "&show=all"), "✓ Posted", count=1)
        self.assertEqual(self.legs(paid), {"MSJNK-KS Transfer": "900.00", "ICICI 333333": "-900.00"})
        self.assertEqual(self.legs(received, "KS"), {"MSJNK-KS Transfer": "-900.00", "HDFC 222222": "900.00"})
        self.assert_tb_is_ledger()

    def test_contra_needs_proof_of_a_transfer(self):
        icici, own = self.transfer_lines()[0], self.own_line.source_ac
        owner = SourceBankCashAc.objects.create(source_ac="HDFC SB 444444", fb_code="JK", posting_book="KS")

        def found(*pair, days=0):
            """Matches found for a payment and a receipt of the same amount, looked up from both sides."""
            BankTransactionSource.objects.exclude(pk__in=[self.own_line.pk, self.card_line.pk]).delete()
            (from_ac, paid_text), (to_ac, received_text) = pair
            paid = self.line(from_ac, "1", paid_text, credit=29.5)
            received = self.line(to_ac, "2", received_text, debit=29.5)
            BankTransactionSource.objects.filter(pk=received.pk).update(tran_date=date(2025, 5, 2 + days))
            received.refresh_from_db()
            matches = BankJournalPostingOrchestrator().search_contra([paid, received], {})
            self.assertEqual({pk: [c.pk for c in of] for pk, of in matches.items()} or None,
                             {paid.pk: [received.pk], received.pk: [paid.pk]} if matches else None)
            return bool(matches)

        card = self.card_line.source_ac
        self.assertFalse(found((icici, "Statement Chg Jul-25+GST"), (card, "BUS TICKET REFUND")))
        self.assertFalse(found((icici, "INF/NEFT/BKID0005638/STIPEND"), (own, "IB FUNDS TRANSFER")))
        self.assertTrue(found((icici, "MMT/IMPS/512345678901"), (own, "IMPS-000512345678901-KS")))
        self.assertTrue(found((icici, "NEFT/ICICN12025111412345678"), (own, "NEFT IN12531812345678")))
        self.assertTrue(found((own, "BILLPAY DR-400000XXXXXX1111"), (card, "THANK YOU")))
        self.assertTrue(found((icici, self.TO_HDFC), (own, "CREDIT"), days=4))
        self.assertFalse(found((icici, self.TO_HDFC), (own, "CREDIT"), days=-1))  # received before it was paid
        self.assertFalse(found((icici, "OWN AC/HDFC/00580000222222"), (owner, "CREDIT")))  # names a third account

    def test_returned_cheque_is_a_contra_in_the_same_account(self):
        own = self.own_line.source_ac
        paid = self.line(own, "901", "I/W CHQ RETURN-TRANS-BANK", credit=500)
        back = self.line(own, "902", "I/W CHQ RETURN-TRANSFER INW CLG", debit=500)
        other = self.line(own, "903", "UPI-SOMEBODY", debit=500)
        found = BankJournalPostingOrchestrator().search_contra([paid, back, other], {})
        self.assertEqual({pk: [c.pk for c in of] for pk, of in found.items()}, {paid.pk: [back.pk], back.pk: [paid.pk]})
        with self.assertRaisesMessage(ValidationError, "another bank account"):
            BankJournalPostingOrchestrator().match(pk=paid.pk, contra_pk=other.pk, user=self.user)
        BankJournalPostingOrchestrator().match(pk=paid.pk, contra_pk=back.pk, user=self.user)
        self.assertEqual(self.legs(paid, "KS"), {"KS IB Transfer": "500.00", "HDFC 222222": "-500.00"})
        self.assertEqual(self.legs(back, "KS"), {"KS IB Transfer": "-500.00", "HDFC 222222": "500.00"})
        self.assertFalse(GlHeader.objects.exists())

    def test_only_the_match_with_the_best_proof_is_shown(self):
        icici, paid = self.transfer_lines()
        near, same = (self.line(self.own_line.source_ac, tran_id, debit=900) for tran_id in ("801", "802"))
        lines = BankTransactionSource.objects
        lines.filter(pk=paid.pk).update(narration=self.TO_HDFC + "/512345678901")
        paid.refresh_from_db()
        search = BankJournalPostingOrchestrator().search_contra
        self.assertEqual([(c.pk, c.same_reference) for c in search([paid], {})[paid.pk]], [(near.pk, False), (same.pk, False)])
        lines.filter(pk=same.pk).update(narration="IMPS/512345678901", tran_date=date(2025, 5, 11))
        self.assertEqual([(c.pk, c.same_reference) for c in search([paid], {})[paid.pk]], [(same.pk, True)])
        self.assertEqual(search([near], {}), {})

    def test_one_month_shown_and_filled(self):
        self.client.force_login(self.user)
        lines = BankTransactionSource.objects.filter(pk__in=(self.card_line.pk, self.refund.pk))
        lines.update(narration="501X", gl_account=None)
        lines.filter(pk=self.card_line.pk).update(tran_date=date(2025, 4, 30))
        lines.filter(pk=self.refund.pk).update(tran_date=date(2025, 5, 1))
        BankPostingRule.objects.create(
            applies_to="CARD", narration_text="501X", account=ChartOfAccount.objects.get(account_name="Travelling Expenses")
        )
        BankPostingRule.objects.create(
            applies_to="BANK", narration_text="501X", account=ChartOfAccount.objects.get(account_name="Travelling Expenses")
        )
        url = reverse("bank_transactions_post_journal_entries") + "?source_ac=HDFC+CC+111111&month=2025-04"
        page = self.client.get(url)
        self.assertContains(page, "30-04-2025")
        self.assertNotContains(page, "01-05-2025")
        self.client.post(url, {"action": "fill", "row": [row["line"].pk for row in page.context["page"]]})
        self.assertEqual(
            list(lines.order_by("tran_date").values_list("gl_account", flat=True)), ["Travelling Expenses", None]
        )
        for other in (url.replace("&month=2025-04", ""), url.replace("2025-04", "1999-01")):  # no month: no rows, no fill
            self.assertContains(self.client.get(other), "Select a month.")
            self.assertContains(self.client.post(other, {"action": "fill"}), "Select a month first")

    def test_all_banks_and_all_months_are_shown_but_not_filled(self):
        self.client.force_login(self.user)
        base = reverse("bank_transactions_post_journal_entries")
        card = BankTransactionSource.objects.filter(pk=self.card_line.pk)
        card.update(narration="501X", gl_account=None, tran_date=date(2025, 4, 30))
        BankPostingRule.objects.create(
            applies_to="CARD", narration_text="501X", account=ChartOfAccount.objects.get(account_name="Travelling Expenses")
        )
        start = {"tran_date__range": (date(2025, 4, 1), date(2026, 3, 31))}
        everything = set(BankTransactionSource.objects.filter(**start).values_list("pk", flat=True))

        def shown(source_ac, month):
            page = self.client.get(base, {"source_ac": source_ac, "month": month, "show": "all"})
            return page, {row["line"].pk for row in page.context["page"]}

        page, rows = shown("all", "all")
        self.assertEqual(rows, everything)
        self.assertContains(page, "<strong>HDFC CC 111111</strong>")
        self.assertEqual(shown("all", "2025-04")[1], {self.card_line.pk})
        one_card = set(BankTransactionSource.objects.filter(source_ac_id="HDFC CC 111111", **start).values_list("pk", flat=True))
        self.assertEqual(shown("HDFC CC 111111", "all")[1], one_card)
        self.assertLess(one_card, everything)
        answer = self.client.post(f"{base}?source_ac=all&month=all", {"action": "fill", "row": list(rows)})
        self.assertContains(answer, "Select one month first")
        self.assertIsNone(card.get().gl_account)

    def test_fill_button_needs_no_tick(self):
        self.client.force_login(self.user)
        url = reverse("bank_transactions_post_journal_entries") + "?source_ac=HDFC+CC+111111&month=2025-05"
        BankPostingRule.objects.create(
            applies_to="BANK", narration_text="501X", account=ChartOfAccount.objects.get(account_name="Travelling Expenses")
        )
        BankTransactionSource.objects.filter(pk=self.card_line.pk).update(narration="501X")
        data = {"action": "fill", "row": [self.card_line.pk, self.refund.pk]}
        typed = f"account_{self.refund.pk}"
        self.assertContains(self.client.post(url, data | {typed: "Nope"}), "Nope is not in the Chart")
        page = self.client.post(url, data | {typed: "Software Expenses"}, follow=True)
        self.assertContains(page, "GL accounts filled in 2 transactions; 0 have no account yet.")
        self.card_line.refresh_from_db(), self.refund.refresh_from_db()
        self.assertEqual((self.card_line.gl_account, self.refund.gl_account), ("Travelling Expenses", "Software Expenses"))
        self.assertFalse(GlHeader.objects.exists())
        self.assertContains(self.client.post(url, {"action": "post"}), "Tick at least one transaction")
