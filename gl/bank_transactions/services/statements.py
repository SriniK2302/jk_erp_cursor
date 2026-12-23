"""Statements of a card account (HDFC credit card): the files, their account summary and their transaction lines.

A statement is read from its PDF, else its spreadsheet, and counts as read only if it agrees with its own account
summary: opening - payments/credits + purchases/debits + finance = total dues, and the lines add up to the
payments/credits and to the purchases/debits plus finance.
"""
import csv
import hashlib
import re
from functools import lru_cache
from datetime import date, datetime
from decimal import Decimal as D
from pathlib import Path

import openpyxl
import pdfplumber
from django.conf import settings
from dotenv import dotenv_values

from . import statement_progress as progress

MONEY = r"-?[\d,]+\.\d\d"
LINE = re.compile(rf"^(\d\d/\d\d/(?:20)?\d\d)\b.*?({MONEY})\s*(Cr|l)?\s*$")  # the year has 4 digits, or 2 on statements up to 2013; a description follows the date (a due-date row has none)
BANKS = r"(?:HDFC|HSBC|ICICI|Kotak|SBI|Amex|FASTag)"
OLD_NAME = re.compile(rf"^FY\d\d (?P<account>{BANKS} .+?) (?P<y>20\d\d) (?P<m>\d\d) (?P<d>\d\d)(?: (?:v\d|RF))?\.(?P<ext>pdf|xlsx|xlsm|xls|csv|ods)$", re.I)
NEW_NAME = re.compile(rf"^FY\d\d M(?P<yy>\d\d)(?P<m>\d\d) (?P<account>{BANKS} .+?)(?: (?:v\d|RF))?\.(?P<ext>pdf|xlsx|xlsm|xls|csv|ods)$", re.I)
NOT_STATEMENTS = ("Annual", "Unbilled", "Overdue", "GST Invoice", "Consolidated")
NEAR_PAISE = D("0.01")
NEAR = D("1")


def _num(text):
    return D(str(text).replace(",", "").strip())


def _summary(text):
    """(opening, payments/credits, purchases/debits, finance, total dues) from the PDF text, or None."""
    row = re.search(rf"({MONEY})\s+({MONEY})\s+({MONEY})\s+({MONEY})\s+({MONEY})", text)
    if row:
        return tuple(_num(x) for x in row.groups())
    new = re.search(rf"C({MONEY}) C({MONEY}) \+ C({MONEY}) \+ C({MONEY})", text)  # layout from Nov 2025
    due = re.search(rf"_ C({MONEY})", text)
    if new and due:
        return tuple(_num(x) for x in (*new.groups(), due.group(1)))
    return None


SBI_LINE = re.compile(rf"^(\d\d \w{{3}} \d\d) (.*?)\s*({MONEY}) ([CD])\b")  # 20 Mar 21 ANNUAL FEE CHARGED ... 1,499.00 D
SBI_TAX = re.compile(rf"^([^\d].*?)\s*({MONEY}) ([CD])\b")  # IGST DB @ 18.00% 269.82 D: no date, belongs to the line above
SBI_END = ("Transactions highlighted", "C=Credit", "Important Messages", "SAVINGS AND BENEFITS")


try:  # hand-typed scans: a local file, not in the repository
    from .typed_statements import IMAGE_TEXT, SBI_TYPED
except ImportError:
    IMAGE_TEXT, SBI_TYPED = {}, {}


def parse_sbi_text(text):
    """(summary, lines) of an SBI Card statement: dated lines 'dd Mon yy narration amount C|D', and the tax lines under them."""
    for number, typed in SBI_TYPED.items():
        if number in text:
            return typed
    lines, day, inside = [], None, False
    for raw in text.splitlines():
        raw = raw.strip()
        inside = "Transaction Details" in raw or (inside and not raw.startswith(SBI_END))
        found = SBI_LINE.match(raw)
        if found:
            day, inside = datetime.strptime(found.group(1), "%d %b %y").date(), True
            lines.append((day, found.group(2)[:60], _num(found.group(3)), found.group(4) == "C"))
        elif inside and day and (tax := SBI_TAX.match(raw)):
            lines.append((day, tax.group(1)[:60], _num(tax.group(2)), tax.group(3) == "C"))
    return _summary(text), lines


KOTAK_CC_SUMMARY = re.compile(rf"Rs\.({MONEY}) - Rs\.({MONEY}) \+ Rs\.({MONEY}) = Rs\.({MONEY})")  # previous due - payments + purchases = total due
KOTAK_CC_LINE = re.compile(rf"^(\d\d/\d\d/\d{{4}}) (.*?)\s*({MONEY})( Cr)?$")


def _kotak_cc_net(summary, lines):
    """The summary with credits inside the purchases section (a refund) moved to payments: Kotak prints 'Purchases & Other Charges' net of them."""
    if not summary:
        return summary
    ob, pay, pur, fin, due = summary
    extra = sum(a for _, _, a, credit in lines if credit) - pay
    return (ob, pay + extra, pur + extra, fin, due) if extra > 0 else summary


def parse_kotak_cc_text(text):
    """(summary, lines) of a Kotak credit card statement: 'Rs.opening - Rs.payments + Rs.purchases = Rs.due', then lines 'dd/mm/yyyy narration amount [Cr]'.
    A line with Cr is a payment or credit; any other is a purchase or charge."""
    found = KOTAK_CC_SUMMARY.search(text)
    summary = (_num(found[1]), _num(found[2]), _num(found[3]), D(0), _num(found[4])) if found else None
    lines = []
    for raw in text.splitlines():
        row = KOTAK_CC_LINE.match(raw.strip())
        if row:
            lines.append((datetime.strptime(row[1], "%d/%m/%Y").date(), row[2][:60], _num(row[3]), bool(row[4])))
    return _kotak_cc_net(summary, lines), lines


def parse_kotak_cc_rows(rows):
    """parse_kotak_cc_text for the rows of a Kotak credit card sheet (the PDF turned into a table): the summary is four cells 'Previous Amount Due
    Rs. ...', a line is a date cell, a narration cell and an amount cell (the last, 'nnn.nn Cr' for a credit); a lone number under a line is not one."""
    rows = [r for r in ([c for c in r if c not in (None, "")] for r in rows) if r]
    figures = next(([re.search(rf"Rs\.\s*({MONEY})", str(c)) for c in r] for r in rows if len(r) == 4 and str(r[0]).startswith("Previous Amount Due")), None)
    summary = (_num(figures[0][1]), _num(figures[1][1]), _num(figures[2][1]), D(0), _num(figures[3][1])) if figures and all(figures) else None
    lines = []
    for r in rows:
        if hasattr(r[0], "date") and len(r) >= 3:
            last = " ".join(r[-1].split()) if isinstance(r[-1], str) else f"{r[-1]:.2f}"  # a number cell (529, 3115.2) or '2.00 Cr'
            amount = re.match(rf"^({MONEY})( +Cr)?$", last)
            if amount:
                narration = " ".join(str(r[1]).split())[:60]
                lines.append((r[0].date(), narration, _num(amount[1]), bool(amount[2])))
        elif len(r) == 4 and (head := re.match(r"Date\s*\n(\d\d/\d\d/\d{4})$", str(r[0]))):  # a statement with one payment: its date, narration and amount are in the header cells
            narration = str(r[1]).split("Payments and Other Credits\n")[-1].split("\n")[0]
            for amount in re.finditer(rf"({MONEY})( +Cr)?", str(r[3]).split("\n", 1)[-1]):
                if _num(amount[1]):
                    lines.append((datetime.strptime(head[1], "%d/%m/%Y").date(), narration[:60], _num(amount[1]), bool(amount[2])))
    return _kotak_cc_net(summary, lines), lines


HSBC_PERIOD = re.compile(r"(\d\d) ?([A-Z]{3}) ?(\d{4}) TO (\d\d) ?([A-Z]{3}) ?(\d{4})", re.I)  # 08 MAY 2009 To 07 JUN 2009, or 08OCT2008 TO 07NOV2008
HSBC_MONEY = rf"({MONEY})(?: ?(CR))?"  # a closing or opening balance in credit is printed with CR
HSBC_CARD = re.compile(r"(?:A/c|Main card number)\s*-?\s*(\d{4}) (\d{4}) (\d{4}) (\d{4})", re.I)


def is_hsbc_text(text):
    return "HSBC" in text and "OPENING BALANCE" in text and bool(HSBC_PERIOD.search(text))


def hsbc_card(text):
    """(last 4 digits, full card number) of the card the statement is of (the one on the cheque line), or None."""
    found = HSBC_CARD.search(text)
    return (found.group(4), " ".join(found.groups())) if found else None


def parse_hsbc_text(text):
    """(summary, lines) of an HSBC credit card statement. The lines show day and month; the year comes from the statement period.
    A closing or opening balance in credit (CR) is negative; payments are the lines marked CR."""
    period = HSBC_PERIOD.search(text)
    end = datetime.strptime(" ".join(period.group(4, 5, 6)), "%d %b %Y").date()
    summary, lines = None, []
    for raw in (r.strip() for r in text.splitlines()):
        total = re.match(rf"^{HSBC_MONEY} ([\d,]+\.\d\d) ([\d,]+\.\d\d) {HSBC_MONEY}$", raw)  # opening, purchases, payments, closing
        old = re.match(rf"^({MONEY}) - ([\d,]+\.\d\d) \+ ([\d,]+\.\d\d) = ({MONEY})$", raw)  # opening - payments + purchases = closing (2008)
        if total:
            sign = lambda amount, credit: -_num(amount) if credit else _num(amount)
            summary = (sign(total.group(1), total.group(2)), _num(total.group(4)), _num(total.group(3)), D(0), sign(total.group(5), total.group(6)))
        elif old:
            summary = (_num(old.group(1)), _num(old.group(2)), _num(old.group(3)), D(0), _num(old.group(4)))
        row = re.match(rf"^(?:\d\d[A-Z]{{3}} )?(\d\d)([A-Z]{{3}}) (.*?) ([\d,]+\.\d\d)( ?CR)?$", raw)
        if row and not row.group(3).startswith(("NET OUTSTANDING", "OUTSTANDING")):
            day = datetime.strptime(f"{row.group(1)} {row.group(2)} {end.year}", "%d %b %Y").date()
            day = day.replace(year=end.year - 1) if day > end else day  # a charge may be dated before the period starts, never after it ends
            lines.append((day, row.group(3)[:60], _num(row.group(4)), bool(row.group(5))))
    return summary, lines


def _undouble(raw):
    """Some statements print an amount with every character twice ('2233,,554477..0000' for 23,547.00); give its last tokens back as printed once."""
    tokens = raw.split()
    for i in (-1, -2):
        if len(tokens) >= 2 and len(tokens[i]) % 2 == 0 and all(tokens[i][j] == tokens[i][j + 1] for j in range(0, len(tokens[i]), 2)):
            once = tokens[i][::2]
            if once == "Cr" or re.fullmatch(MONEY, once):
                tokens[i] = once
    return " ".join(tokens)


def parse_pdf_text(text):
    """(summary, lines): lines are (date, description, amount, is_credit)."""
    if "SBI Card" in text:
        return parse_sbi_text(text)
    if is_hsbc_text(text):
        return parse_hsbc_text(text)
    if KOTAK_CC_SUMMARY.search(text):
        return parse_kotak_cc_text(text)
    lines = []
    for raw in text.splitlines():
        raw = _undouble(re.sub(r"^null", "", raw.strip()).replace("|", " "))  # the PDF text sometimes starts a line with 'null'
        found = LINE.match(raw)
        if not found or "Statement" in raw or "Due" in raw or not re.search("[A-Za-z]", raw[len(found.group(1)):]):  # a due-date row has no description
            continue
        day = datetime.strptime(found.group(1), "%d/%m/%Y" if len(found.group(1)) == 10 else "%d/%m/%y").date()
        credit = found.group(3) == "Cr" or bool(re.search(rf"\+\s*C\s*{MONEY}\s*l?$", raw))
        lines.append((day, re.sub(r"^\d\d:\d\d(:\d\d)?\s*", "", raw[len(found.group(1)):].strip())[:60], _num(found.group(2)), credit))
    return _summary(text), lines


def parse_sheet_rows(rows):
    """(summary, lines) from a spreadsheet statement of the 2024-25 layout; rows are lists of cell texts."""
    rows = list(rows)
    if any(str(c).startswith("Previous Amount Due") for r in rows[:15] for c in r if c):
        return parse_kotak_cc_rows(rows)
    summary, lines, after_head = None, [], False
    for r in rows:
        r = [str(c).strip() for c in r if c is not None and str(c).strip() != ""]
        if after_head and len(r) >= 5 and re.match(r"^-?[\d,]+(\.\d+)?$", r[0]):
            summary, after_head = tuple(_num(x) for x in r[:5]), False
        after_head = after_head or (bool(r) and r[0] == "Opening Bal")
        dated = [i for i, c in enumerate(r) if re.match(r"^\d\d-[A-Za-z]{3}-\d\d$", c)]
        if dated and len(r) > 2 and re.match(r"^\d\d/\d\d/20\d\d", r[2]) and len(r) >= dated[0] + 3:
            i = dated[0]
            amount = max(_num(r[i + 1]), _num(r[i + 2]))
            lines.append((datetime.strptime(r[2][:10], "%d/%m/%Y").date(), r[3][:50], amount, "Cr" in r[:i]))
    return summary, lines


def problems(summary, lines):
    """What is wrong with a reading of a statement; empty when it agrees with its own summary."""
    if not summary:
        return ["The account summary was not found."]
    ob, pay, pur, fin, due = summary
    found = []
    if abs(ob - pay + pur + fin - due) > NEAR:
        found.append("The account summary does not add up.")
    credits = sum(a for _, _, a, c in lines if c)
    debits = sum(a for _, _, a, c in lines if not c)
    if abs(credits - pay) > NEAR:
        found.append(f"Credits on the lines {credits:,.2f} differ from the summary {pay:,.2f}.")
    if abs(debits - (pur + fin)) > NEAR:
        found.append(f"Debits on the lines {debits:,.2f} differ from the summary {pur + fin:,.2f}.")
    return found


def is_balance_header(text):
    """True for a transaction-table header that has a balance column beside debits and credits (a running balance)."""
    t = text.lower().replace("closingbalance", "closing balance")
    return ("balance" in t and ("debit" in t or "withdraw" in t) and ("credit" in t or "deposit" in t)
            and ("date" in t or "tran" in t))  # a transactions table, not a card's summary of totals


def has_balance_column(path, password=""):
    """True when the file's transaction table carries a running balance (looked for in the first pages / first rows)."""
    try:
        if path.suffix.lower() == ".pdf":
            with pdfplumber.open(path, password=password) as pdf:
                return any(is_balance_header(line) for page in pdf.pages[:3] for line in (page.extract_text() or "").splitlines())
        if path.suffix.lower() == ".csv":
            with open(path, newline="", encoding="utf-8-sig") as handle:
                return any(is_balance_header(" ".join(row)) for _, row in zip(range(40), csv.reader(handle)))
        if path.suffix.lower() == ".xlsx":
            rows = openpyxl.load_workbook(path, read_only=True, data_only=True).worksheets[0].iter_rows(max_row=40, values_only=True)
            return any(is_balance_header(" ".join(str(c) for c in row if c is not None)) for row in rows)
    except Exception:  # a locked or damaged file has no readable balance column
        pass
    return False


def _cell_number(value):
    """A cell's amount as Decimal: blank is 0; commas, 'Cr' and 'Dr' are ignored."""
    text = str(value if value is not None else "").replace(",", "").replace("Cr", "").replace("Dr", "").strip()
    return D(text) if re.fullmatch(r"-?\d+(\.\d+)?", text) else D(0)


def _cell_date(value):
    if isinstance(value, datetime):
        return value.date()
    for form in ("%Y-%m-%d", "%d-%b-%y", "%d-%b-%Y", "%d/%b/%Y", "%d/%m/%Y", "%d/%m/%y"):
        try:
            return datetime.strptime(str(value).strip()[:11 if "%b" in form else 10], form).date()
        except ValueError:
            continue
    return None


def parse_running_balance(rows):
    """{'opening', 'closing', 'lines': [(date, text, amount, is_credit)], 'problems'} from the rows of a sheet or csv that
    has a balance column. is_credit: money in. The sign of the debit and credit columns differs between banks, so the
    convention under which every line's balance follows from the one before is the one used; if none does, problems says so."""
    rows = [list(r) for r in rows]
    head = next((i for i, r in enumerate(rows) if is_balance_header(" ".join(str(c) for c in r if c is not None))), None)
    if head is None:
        return {"opening": None, "closing": None, "lines": [], "problems": ["No balance column was found."]}
    names = [str(c or "").lower() for c in rows[head]]
    find = lambda *words, skip=(): next((i for i, n in enumerate(names) if any(w in n for w in words) and not any(k in n for k in skip)), None)
    cols = {"date": find("date", skip=("value",)), "text": find("narration", "description", "particular"),
            "debit": find("debit", "withdraw", skip=("net",)), "credit": find("credit", "deposit", skip=("net",)),
            "balance": find("balance", skip=("net",))}
    if None in cols.values():
        return {"opening": None, "closing": None, "lines": [], "problems": ["The statement columns were not recognised."]}
    body = [(_cell_date(r[cols["date"]]) if len(r) > cols["date"] else None, r) for r in rows[head + 1:]]
    body = [(d, r) for d, r in body if d and len(r) > cols["balance"] and str(r[cols["balance"]] or "").strip()]
    forward = next((_cell_number(r[cols["balance"]]) for _, r in body if re.match(r"BALANCE B/?F", str(r[cols["text"]] or ""), re.I)), None)  # the opening, not a line
    body = [(d, r) for d, r in body if not re.match(r"BALANCE B/?F", str(r[cols["text"]] or ""), re.I)]
    if not body:
        return {"opening": None, "closing": None, "lines": [], "problems": ["No lines were found."]}
    if len(body) < 2:
        return {"opening": None, "closing": None, "lines": [], "problems": ["One line cannot show which column is money in."]}
    tried = []
    for debit_is_in in (True, False):
        lines, balances, ok = [], ([] if forward is None else [forward]), True
        for d, r in body:
            debit, credit = _cell_number(r[cols["debit"]]), _cell_number(r[cols["credit"]])
            money_in, money_out = (debit, credit) if debit_is_in else (credit, debit)
            balance = _cell_number(r[cols["balance"]])
            if balances and abs(balances[-1] + money_in - money_out - balance) > NEAR_PAISE:
                ok = False
                tried.append(f"line {len(lines) + 1} ({d:%d-%m-%Y}): balance {balance:,.2f} does not follow from {balances[-1]:,.2f}.")
                break
            balances.append(balance)
            lines.append((d, str(r[cols["text"]] or "")[:50], money_in or money_out, bool(money_in)))
        if ok:
            opening = forward if forward is not None else balances[0] - (lines[0][2] if lines[0][3] else -lines[0][2])
            return {"opening": opening, "closing": balances[-1], "lines": lines, "problems": []}
    return {"opening": None, "closing": None, "lines": [], "problems": tried[:1] or ["The running balance does not agree."]}


PDF_ROW = re.compile(rf"^(\d\d/\d\d/\d\d)\s+(.*?)\s+\S+\s+\d\d/\d\d/\d\d\s+({MONEY})\s+({MONEY})$")  # date narration ref value-date amount balance
PDF_SUMMARY = re.compile(rf"^({MONEY})\s+(\d+)\s+(\d+)\s+({MONEY})\s+({MONEY})\s+({MONEY})$", re.M)  # opening, dr count, cr count, debits, credits, closing


def parse_running_balance_text(text):
    """parse_running_balance for the text of a bank PDF whose rows read 'date narration ref value-date amount balance' (HDFC).

    The amount's column (withdrawal or deposit) is not in the text; it is read from how the balance moved. The opening,
    totals and closing come from the statement's own summary row, and every figure must agree with the lines."""
    summary = PDF_SUMMARY.search(text)
    rows = [PDF_ROW.match(line.strip()) for line in text.splitlines()]
    rows = [m for m in rows if m]
    none = {"opening": None, "closing": None, "lines": []}
    if not rows:
        return {**none, "problems": ["No lines were found."]}
    if not summary:
        return {**none, "problems": ["The opening balance was not found."]}
    opening, debits, credits, closing = (_num(summary.group(i)) for i in (1, 4, 5, 6))
    lines, balance = [], opening
    for m in rows:
        day, amount, after = datetime.strptime(m.group(1), "%d/%m/%y").date(), _num(m.group(3)), _num(m.group(4))
        if abs(after - balance) != amount:
            return {**none, "problems": [f"line {len(lines) + 1} ({day:%d-%m-%Y}): balance {after:,.2f} does not follow from {balance:,.2f}."]}
        lines.append((day, m.group(2)[:50], amount, after > balance))
        balance = after
    money_in, money_out = sum(a for _, _, a, i in lines if i), sum(a for _, _, a, i in lines if not i)
    if abs(balance - closing) > NEAR_PAISE or abs(money_in - credits) > NEAR_PAISE or abs(money_out - debits) > NEAR_PAISE:
        return {**none, "problems": ["The lines do not agree with the statement's own summary."]}
    return {"opening": opening, "closing": closing, "lines": lines, "problems": []}


SB_ACCOUNT = re.compile(r"Account Number\s*:\s*(\d+)")
SB_OPENING = re.compile(rf"Opening Balance\s*:\s*({MONEY})")
SB_ROW = re.compile(rf"^(\d\d/\d\d/\d{{4}})\s+(.*?)\s+({MONEY})\s+({MONEY})\s+({MONEY})$")  # date narration withdrawal deposit balance
RD_ROW = re.compile(rf"^(\d+)\s+(\d\d/\d\d/\d{{4}})\s+({MONEY})\s+({MONEY})\s+[A-Za-z]+\s+({MONEY})$")  # number due-date paid remaining status balance
SB_TOTALS = re.compile(rf"^({MONEY})\s+({MONEY})\s+({MONEY})\s+({MONEY})$")  # opening, debits, credits, closing


def parse_hdfc_sb_text(text):
    """{last 4 digits of an account: {'opening', 'closing', 'lines': [(date, text, amount, is_credit)], 'problems'}} for the text of an HDFC
    'Account Relationship' savings statement, which holds one section per account. Each section's lines must follow from its opening
    balance and agree with its own SUMMARY (debits, credits, closing)."""
    sections, last4, after_header = {}, None, False
    for line in (l.strip() for l in text.splitlines()):
        account = SB_ACCOUNT.match(line)
        if account:
            last4 = account.group(1)[-4:]
            sections.setdefault(last4, {"opening": None, "rows": [], "totals": None, "rd": []})
        elif last4 is None:
            continue
        elif SB_OPENING.search(line) and sections[last4]["opening"] is None:
            sections[last4]["opening"] = _num(SB_OPENING.search(line).group(1))
        elif RD_ROW.match(line):
            sections[last4]["rd"].append(RD_ROW.match(line).groups())
        elif SB_ROW.match(line):
            sections[last4]["rows"].append(SB_ROW.match(line).groups())
        elif after_header and SB_TOTALS.match(line):
            sections[last4]["totals"] = [_num(g) for g in SB_TOTALS.match(line).groups()]
        after_header = line.startswith("Opening Balance Debit Amount")
    return {last4: _check_rd_section(found["rd"]) if found["rd"] else _check_sb_section(found["opening"], found["rows"], found["totals"])
            for last4, found in sections.items()}


def sb_account_kinds(text):
    """{last 4 digits: (full account number, 'RD' or 'SB')} for each account of an HDFC 'Account Relationship' statement."""
    found, number = {}, None
    for line in (l.strip() for l in text.splitlines()):
        if SB_ACCOUNT.match(line):
            number = SB_ACCOUNT.match(line).group(1)
        elif number and line.startswith("Account Type"):
            found[number[-4:]] = (number, "RD" if re.match(r"Account Type\s*:\s*RD", line) else "SB")
            number = None
    return found


def _check_rd_section(rows):
    """A recurring deposit lists its instalments (number, due date, amount paid, balance). Each instalment is a credit; the balance
    must grow by the instalment, and the opening is the balance before the first one listed."""
    rows = sorted(rows, key=lambda r: int(r[0]))
    lines, balance = [], _num(rows[0][4]) - _num(rows[0][2])
    opening = balance
    for number, day, paid, _, after in rows:
        if abs(balance + _num(paid) - _num(after)) > NEAR_PAISE:
            return {"opening": None, "closing": None, "lines": [], "problems": [f"instalment {number}: balance {_num(after):,.2f} does not follow from {balance:,.2f}."]}
        lines.append((datetime.strptime(day, "%d/%m/%Y").date(), f"RD instalment {number}", _num(paid), True))
        balance = _num(after)
    return {"opening": opening, "closing": balance, "lines": lines, "problems": []}


def _check_sb_section(opening, rows, totals):
    none = {"opening": None, "closing": None, "lines": []}
    if opening is None or totals is None:
        return {**none, "problems": ["The opening balance or the summary was not found."]}
    if not rows:
        return {**none, "problems": ["No lines were found."]}
    lines, balance = [], opening
    for day, narration, out, money_in, after in rows:
        out, money_in, after, day = _num(out), _num(money_in), _num(after), datetime.strptime(day, "%d/%m/%Y").date()
        if abs(balance - out + money_in - after) > NEAR_PAISE:
            return {**none, "problems": [f"line {len(lines) + 1} ({day:%d-%m-%Y}): balance {after:,.2f} does not follow from {balance:,.2f}."]}
        lines.append((day, narration[:50], money_in or out, bool(money_in)))
        balance = after
    debits, credits = sum(a for _, _, a, c in lines if not c), sum(a for _, _, a, c in lines if c)
    if abs(balance - totals[3]) > NEAR_PAISE or abs(debits - totals[1]) > NEAR_PAISE or abs(credits - totals[2]) > NEAR_PAISE or opening != totals[0]:
        return {**none, "problems": ["The lines do not agree with the statement's own summary."]}
    return {"opening": opening, "closing": balance, "lines": lines, "problems": []}


def read_running_balance(path, password="", account=""):
    """parse_running_balance for a .csv or .xlsx file; for a .pdf parse_running_balance_text, or, for an HDFC savings statement
    that holds several accounts, the section of the account (its last token is the last 4 digits)."""
    if path.suffix.lower() == ".pdf":
        with pdfplumber.open(path, password=password) as pdf:
            text = pages_text(pdf)
        if ICICI_SOA.search(text):
            return parse_icici_soa_text(text)
        if hdfc_ca_account(text):
            return parse_hdfc_ca_text(text)
        if hdfc_sb_account(text):
            return parse_hdfc_sb_single_text(text)
        if icici_account(text):
            with pdfplumber.open(path, password=password) as pdf:
                return parse_icici_pdf(pdf)
        if icici_sb_last4(text):
            return parse_icici_sb_text(text)
        kotak = kotak_sb_sections(text)
        if kotak:
            last4 = account.split()[-1] if account else ""
            return next((s for n, s in kotak.items() if n[-4:] == last4), {"opening": None, "closing": None, "lines": [], "problems": [f"Account {last4} is not in the file."]})
        if "Account Relationship Summary" in text:
            last4 = account.split()[-1] if account else ""
            return parse_hdfc_sb_text(text).get(last4) or {"opening": None, "closing": None, "lines": [], "problems": [f"Account {last4} is not in the file."]}
        return parse_running_balance_text(text)
    if path.suffix.lower() == ".csv":
        with open(path, newline="", encoding="utf-8-sig") as handle:
            return parse_running_balance(csv.reader(handle))
    rows = sheet_rows(path)
    return parse_icici_sheet(rows) if icici_sheet(rows) else parse_running_balance(rows)


HDFC_CA_ACCOUNT = re.compile(r"AccountNo\s*:\s*(\d{14})\b")
HDFC_CA_LINE = re.compile(rf"^(\d\d/\d\d/\d\d) (.+?) (\S+) \d\d/\d\d/\d\d ({MONEY}) ({MONEY})$")  # date, narration, reference, value date, amount, balance
HDFC_CA_SUMMARY = re.compile(rf"OpeningBalance DrCount CrCount Debits Credits ClosingBal\s*\n({MONEY}) (\d+) (\d+) ({MONEY}) ({MONEY}) ({MONEY})")


def hdfc_ca_account(text):
    """The 14-digit account number of an HDFC current account 'Statement of account' (a table with a closing balance), or None."""
    found = HDFC_CA_ACCOUNT.search(text)
    kind = re.search(r"AccountType\s*:\s*(\S+)", text)
    ours = found and "WithdrawalAmt" in text and "ClosingBal" in text and "Account Relationship Summary" not in text
    return found.group(1) if ours and kind and "SAVINGS" not in kind.group(1).upper() else None


def parse_hdfc_ca_text(text):
    """parse_running_balance for the text of an HDFC current account statement. A line shows one amount and the balance after it; the balance says
    whether the amount went out or came in. Continued narration lines are skipped. The lines must agree with the statement's own summary
    (opening, counts, debits, credits, closing)."""
    none = {"opening": None, "closing": None, "lines": []}
    summary = HDFC_CA_SUMMARY.search(text)
    if not summary:
        return {**none, "problems": ["The account summary of the statement was not found."]}
    opening, drs, crs, debits, credits, closing = _num(summary[1]), int(summary[2]), int(summary[3]), _num(summary[4]), _num(summary[5]), _num(summary[6])
    lines, balance = [], opening
    for raw in text.splitlines():
        found = HDFC_CA_LINE.match(raw.strip())
        if not found:
            continue
        day, narration, amount, after = datetime.strptime(found[1], "%d/%m/%y").date(), found[2], _num(found[4]), _num(found[5])
        if abs(balance - amount - after) <= NEAR_PAISE:
            lines.append((day, narration[:50], amount, False))
        elif abs(balance + amount - after) <= NEAR_PAISE:
            lines.append((day, narration[:50], amount, True))
        else:
            return {**none, "problems": [f"line {len(lines) + 1} ({day:%d-%m-%Y}): balance {after:,.2f} does not follow from {balance:,.2f}."]}
        balance = after
    out, money_in = [a for _, _, a, c in lines if not c], [a for _, _, a, c in lines if c]
    if (len(out), len(money_in)) != (drs, crs) or abs(sum(out) - debits) > NEAR_PAISE or abs(sum(money_in) - credits) > NEAR_PAISE or abs(balance - closing) > NEAR_PAISE:
        return {**none, "problems": ["The lines do not agree with the statement's own summary."]}
    return {"opening": opening, "closing": balance, "lines": lines, "problems": []}


HDFC_SB_ACCOUNT = re.compile(r"Account number\s*:\s*(\d{14})\b")
HDFC_SB_LINE = re.compile(rf"^(\d\d/\d\d/\d{{4}})\s(?:(.*?)\s)?\d\d/\d\d/\d{{4}} ({MONEY}) ({MONEY}) ({MONEY})$")  # date, narration and reference (the narration may wrap on other lines), value date, withdrawal, deposit, balance
HDFC_SB_SUMMARY = re.compile(rf"Opening Balance Dr Count Cr Count Debits Credits Closing Balance\s*\n({MONEY}) (\d+) (\d+) ({MONEY}) ({MONEY}) ({MONEY})")


def hdfc_sb_account(text):
    """The 14-digit account number of an HDFC savings 'Statement of account' of one account, or None. Two layouts: 'Withdrawal Amount Deposit Amount
    Closing Balance' (to FY22), and, from FY23, the table of a current account statement (WithdrawalAmt, ClosingBal) that is not a current account."""
    found = HDFC_SB_ACCOUNT.search(text)
    ours = found and "Withdrawal Amount Deposit Amount Closing Balance" in text and "Account Relationship Summary" not in text
    if ours and not hdfc_ca_account(text):
        return found.group(1)
    table = HDFC_CA_ACCOUNT.search(text)
    again = table and "WithdrawalAmt" in text and "ClosingBal" in text and "Account Relationship Summary" not in text
    return table.group(1) if again and not hdfc_ca_account(text) else None


def parse_hdfc_sb_single_text(text):
    """parse_running_balance for the text of an HDFC savings statement of one account. A line has its withdrawal and its deposit; the balance
    after it must follow. The lines must agree with the statement's own summary (opening, counts, debits, credits, closing)."""
    if "WithdrawalAmt" in text:  # the table layout from FY23 prints one amount and the balance after it, as a current account does
        return parse_hdfc_ca_text(text)
    none = {"opening": None, "closing": None, "lines": []}
    summary = HDFC_SB_SUMMARY.search(text)
    if not summary:
        return {**none, "problems": ["The account summary of the statement was not found."]}
    opening, drs, crs, debits, credits, closing = _num(summary[1]), int(summary[2]), int(summary[3]), _num(summary[4]), _num(summary[5]), _num(summary[6])
    lines, balance, empty = [], opening, 0  # the bank counts its first line, a 0.00 / 0.00 line showing the opening balance, as a debit
    for raw in text.splitlines():
        found = HDFC_SB_LINE.match(raw.strip())
        if not found:
            continue
        day, out, money_in, after = datetime.strptime(found[1], "%d/%m/%Y").date(), _num(found[3]), _num(found[4]), _num(found[5])
        if abs(balance - out + money_in - after) > NEAR_PAISE:
            return {**none, "problems": [f"line {len(lines) + 1} ({day:%d-%m-%Y}): balance {after:,.2f} does not follow from {balance:,.2f}."]}
        if out or money_in:
            lines.append((day, (found[2] or "")[:50], money_in or out, bool(money_in)))
        else:
            empty += 1
        balance = after
    out_n, in_n = empty + sum(1 for *_, c in lines if not c), sum(1 for *_, c in lines if c)
    if (out_n, in_n) != (drs, crs) or abs(sum(a for _, _, a, c in lines if not c) - debits) > NEAR_PAISE \
            or abs(sum(a for _, _, a, c in lines if c) - credits) > NEAR_PAISE or abs(balance - closing) > NEAR_PAISE:
        return {**none, "problems": ["The lines do not agree with the statement's own summary."]}
    return {"opening": opening, "closing": balance, "lines": lines, "problems": []}


KOTAK_ACCOUNT = re.compile(r"Account No\.\s*(\d{10})\b")
KOTAK_LINE = re.compile(rf"^(\d\d-[A-Za-z]{{3}}-\d\d)(.*?)\s+({MONEY})\s+({MONEY})\((Cr|Dr)\)$")  # date glued to the narration, amount, balance
KOTAK_SUMMARY = (re.compile(rf"OpeningBalance\s+({MONEY})\((Cr|Dr)\)"), re.compile(rf"TotalWithdrawalAmount\s+(\d+)No\.ofTransactions\s+({MONEY})\(Dr\)"),
                 re.compile(rf"TotalDepositAmount\s+(\d+)No\.ofTransactions\s+({MONEY})\(Cr\)"), re.compile(rf"ClosingBalance\s+({MONEY})\((Cr|Dr)\)"))


def _kotak_balance(amount, side):
    return -_num(amount) if side == "Dr" else _num(amount)


def parse_kotak_sb_section(section):
    """parse_running_balance for the text of one account section of a Kotak 'Statement of Banking Account': a line has one amount and the balance
    after it ('(Cr)' or '(Dr)'); the first line is the opening balance. The lines must follow from the opening and agree with the section's own
    summary (counts, withdrawals, deposits, closing)."""
    none = {"opening": None, "closing": None, "lines": []}
    found = [p.search(section) for p in KOTAK_SUMMARY]
    if not all(found):
        return {**none, "problems": ["The account summary of the statement was not found."]}
    opening, (drs, debits), (crs, credits), closing = _kotak_balance(found[0][1], found[0][2]), (int(found[1][1]), _num(found[1][2])), (int(found[2][1]), _num(found[2][2])), _kotak_balance(found[3][1], found[3][2])
    lines, balance = [], None
    for raw in (l.strip() for l in section.splitlines()):
        m = KOTAK_LINE.match(raw)
        if not m:
            continue
        day, narration, amount, after = datetime.strptime(m[1], "%d-%b-%y").date(), m[2], _num(m[3]), _kotak_balance(m[4], m[5])
        if "OPENINGBALANCE" in narration:
            balance = after
            continue
        if balance is None:
            return {**none, "problems": ["The opening balance line was not found."]}
        if abs(balance - amount - after) <= NEAR_PAISE:
            lines.append((day, narration[:50], amount, False))
        elif abs(balance + amount - after) <= NEAR_PAISE:
            lines.append((day, narration[:50], amount, True))
        else:
            return {**none, "problems": [f"line {len(lines) + 1} ({day:%d-%m-%Y}): balance {after:,.2f} does not follow from {balance:,.2f}."]}
        balance = after
    out, money_in = [a for _, _, a, c in lines if not c], [a for _, _, a, c in lines if c]
    if (len(out), len(money_in)) != (drs, crs) or abs(sum(out) - debits) > NEAR_PAISE or abs(sum(money_in) - credits) > NEAR_PAISE or balance is None or abs(balance - closing) > NEAR_PAISE or balance is None:
        return {**none, "problems": ["The lines do not agree with the statement's own summary."]}
    return {"opening": opening, "closing": balance, "lines": lines, "problems": []}


KOTAK_NEW_LINE = re.compile(rf"^(\d+)\s+(\d\d \w{{3}} \d{{4}})\s+(.*?)\s*({MONEY})\s+({MONEY})$")
KOTAK_NEW_OPENING = re.compile(rf"Opening Balance\s+-\s+-\s+-\s+({MONEY})")
KOTAK_NEW_SUMMARY = re.compile(rf"Savings Account \(SA\):\s+({MONEY})\s+({MONEY})")


def parse_kotak_sb_new_text(text):
    """parse_running_balance for the newer one-account Kotak 'Savings Account Transactions' statement: numbered lines with one amount and the balance
    after it; the direction comes from the balance. The lines must be numbered 1..n, follow from the opening and end at the summary's closing."""
    none = {"opening": None, "closing": None, "lines": []}
    opening, summary = KOTAK_NEW_OPENING.search(text), KOTAK_NEW_SUMMARY.search(text)
    if not opening or not summary or _num(opening[1]) != _num(summary[1]):
        return {**none, "problems": ["The opening balance of the statement was not found."]}
    lines, balance, serial = [], _num(opening[1]), 0
    for raw in (l.strip() for l in text.split("Account Summary")[0].splitlines()):
        m = KOTAK_NEW_LINE.match(raw)
        if not m:
            continue
        serial += 1
        day, amount, after = datetime.strptime(m[2], "%d %b %Y").date(), _num(m[4]), _num(m[5])
        if int(m[1]) != serial:
            return {**none, "problems": [f"line {serial}: the line numbers do not run in order."]}
        if abs(balance - amount - after) <= NEAR_PAISE:
            lines.append((day, m[3][:50], amount, False))
        elif abs(balance + amount - after) <= NEAR_PAISE:
            lines.append((day, m[3][:50], amount, True))
        else:
            return {**none, "problems": [f"line {serial} ({day:%d-%m-%Y}): balance {after:,.2f} does not follow from {balance:,.2f}."]}
        balance = after
    if abs(balance - _num(summary[2])) > NEAR_PAISE:
        return {**none, "problems": ["The lines do not end at the statement's closing balance."]}
    return {"opening": _num(opening[1]), "closing": balance, "lines": lines, "problems": []}


def kotak_sb_sections(text):
    """{10-digit account number: parse_kotak_sb_section result} for the text of a Kotak consolidated savings statement; {} when the text is not one."""
    if "Savings Account Transactions" in text and KOTAK_ACCOUNT.search(text):
        return {KOTAK_ACCOUNT.search(text)[1]: parse_kotak_sb_new_text(text)}
    parts = KOTAK_ACCOUNT.split(text)
    if len(parts) < 3 or "StatementofBankingAccount" not in text:
        return {}
    return {parts[i]: parse_kotak_sb_section(parts[i + 1]) for i in range(1, len(parts) - 1, 2)}


SHEETS = (".xls", ".xlsx")
ICICI_SB_NUMBER = (re.compile(r"Account Number\s+(\d{12})\b"), re.compile(r"Account no\.\s*(\d{12})\b"), re.compile(r"\b(\d{12}):Int\.Pd"))  # the Detailed Statement; the numbered statement; the bank's own statement
ICICI_SB_MASKED = re.compile(r"Savings Account X+(\d{4})\b")
ICICI_SB_AMOUNT = r"[\d,]+\.\d+"
ICICI_SB_DETAILED = re.compile(rf"^(?:\d+\s+)?(\d\d/\d\d/\d{{4}})\s+\d\d/\d\d/\d{{4}}\s+\S+\s+(.*?)\s*({ICICI_SB_AMOUNT})\s+({ICICI_SB_AMOUNT})\s+({MONEY})$")  # date, value date, cheque, remarks, withdrawal, deposit, balance
ICICI_SB_OWN = re.compile(rf"^(\d\d-\d\d-\d{{4}})\s+(.*?)\s*({MONEY})\s+({MONEY})$")  # date, mode and particulars, amount, balance
ICICI_SB_OWN_OPENING = re.compile(rf"^\d\d-\d\d-\d{{4}}\s+B/F\s+({MONEY})$")


def icici_sb_number(text):
    """The 12-digit account number of an ICICI savings statement (PDF or sheet text), or None."""
    found = next((m for m in (p.search(text) for p in ICICI_SB_NUMBER) if m), None)
    return found.group(1) if found else None


def icici_sb_last4(text):
    """The last 4 digits of the account of an ICICI savings statement: the Detailed Statement (PDF or sheet), or the bank's own statement; else None."""
    number = icici_sb_number(text)
    masked = ICICI_SB_MASKED.search(text)
    return number[-4:] if number else masked.group(1) if masked else None


ICICI_SB_NUMBERED = re.compile(rf"^(\d+)\s+(\d\d\.\d\d\.\d{{4}})\s+(?:\d+\s+)?({MONEY})\s+({MONEY})$")  # serial, date, (cheque), amount, balance
ICICI_SB_CREDIT_LABELS, ICICI_SB_DEBIT_LABELS = ("Credit trxn",), ("DEMAT CHARGES", "Debit trxn", "iDirect trxn")


def parse_icici_sb_numbered_text(text):
    """parse_running_balance for the text of an ICICI savings statement of the numbered layout ('Statement of Transactions in Saving Account no.'):
    each line has a serial, a date, one amount and the balance after it; its remarks wrap on the lines around it. There is no opening balance: the first
    line's direction comes from the label above it (Credit trxn, DEMAT CHARGES, ...), else from the opening that is not negative. The serials must run
    1, 2, 3 ... and every balance must follow from the one before."""
    none = {"opening": None, "closing": None, "lines": []}
    lines = [l.strip() for l in text.split("Legends for transactions")[0].splitlines()]
    rows = [(i, ICICI_SB_NUMBERED.match(l)) for i, l in enumerate(lines)]
    rows = [(i, m) for i, m in rows if m]
    if not rows:
        return {**none, "problems": ["No lines were found."]}
    if [int(m[1]) for _, m in rows] != list(range(1, len(rows) + 1)):
        return {**none, "problems": ["The line numbers of the statement do not run 1, 2, 3 ... without a gap."]}
    first = rows[0][1]
    amount, after, label = _num(first[3]), _num(first[4]), lines[rows[0][0] - 1] if rows[0][0] else ""
    ways = {"out": after + amount, "in": after - amount}
    way = "in" if label in ICICI_SB_CREDIT_LABELS else "out" if label in ICICI_SB_DEBIT_LABELS else None
    if way is None:
        left = [k for k, v in ways.items() if v >= 0]
        way = left[0] if len(left) == 1 else None
    if way is None:
        return {**none, "problems": ["Whether the first line is money in or out is not clear from the statement."]}
    opening, found = ways[way], []
    for i, m in rows:
        following = lines[i + 1] if i + 1 < len(lines) and not ICICI_SB_NUMBERED.match(lines[i + 1]) and not lines[i + 1].startswith("Sincer") else ""
        found.append((datetime.strptime(m[2], "%d.%m.%Y").date(), following[:50], _num(m[3]), _num(m[4])))
    chained = chain_by_date(found, opening)
    if isinstance(chained, str):
        return {**none, "problems": [chained]}
    return {"opening": opening, "closing": chained[-1][3], "lines": [(d, t, a, c) for d, t, a, _, c in chained], "problems": []}


def chain_by_date(rows, opening):
    """rows: [(day, text, amount, balance after)] as printed. Returns [(day, text, amount, balance after, is_credit)], or a problem text.
    Lines of one day can be printed out of order: within a day the lines are taken in the order in which each balance follows from the one before
    (the printed order preferred); across days the printed order is kept."""
    out, balance, start = [], opening, 0
    while start < len(rows):
        end = start
        while end < len(rows) and rows[end][0] == rows[start][0]:
            end += 1
        group, failed = rows[start:end], set()

        def place(left, balance):
            if not left:
                return []
            if (left, balance) in failed:
                return None
            for k in left:
                _, _, amount, after = group[k]
                for credit in (False, True):
                    if abs(balance + (amount if credit else -amount) - after) <= NEAR_PAISE:
                        rest = place(tuple(x for x in left if x != k), after)
                        if rest is not None:
                            return [(k, credit)] + rest
            failed.add((left, balance))
            return None

        placed = place(tuple(range(len(group))), balance)
        if placed is None:
            day, _, _, after = group[0]
            return f"line {start + 1} ({day:%d-%m-%Y}): the lines of this day do not chain from {balance:,.2f}."
        for k, credit in placed:
            out.append((*group[k], credit))
        balance = group[placed[-1][0]][3]
        start = end
    return out


def parse_icici_sb_text(text):
    """parse_running_balance for the text of an ICICI savings statement PDF: the Detailed Statement (withdrawal and deposit columns, no opening
    balance: it is worked back from the first line) or the bank's own statement (one amount and the balance after it; opens with a B/F line).
    Every line's balance must follow from the one before it."""
    if re.search(r"Statement of Transactions in (?:Saving )?Account no\.", text):
        return parse_icici_sb_numbered_text(text)
    none = {"opening": None, "closing": None, "lines": []}
    opening, balance, lines = None, None, []
    for raw in (l.strip() for l in text.splitlines()):
        carried = ICICI_SB_OWN_OPENING.match(raw)
        if carried:
            opening = balance = _num(carried[1])
            continue
        detailed, own = ICICI_SB_DETAILED.match(raw), ICICI_SB_OWN.match(raw)
        if detailed:
            day, narration, out, money_in, after = datetime.strptime(detailed[1], "%d/%m/%Y").date(), detailed[2], _num(detailed[3]), _num(detailed[4]), _num(detailed[5])
        elif own:
            day, narration, after = datetime.strptime(own[1], "%d-%m-%Y").date(), own[2], _num(own[4])
            if balance is None:
                continue
            out, money_in = (_num(own[3]), D(0)) if abs(balance - _num(own[3]) - after) <= NEAR_PAISE else (D(0), _num(own[3]))
        else:
            continue
        if balance is None:
            opening = balance = after + out - money_in
        if abs(balance - out + money_in - after) > NEAR_PAISE:
            return {**none, "problems": [f"line {len(lines) + 1} ({day:%d-%m-%Y}): balance {after:,.2f} does not follow from {balance:,.2f}."]}
        lines.append((day, narration[:50], money_in or out, bool(money_in)))
        balance = after
    if not lines:
        return {**none, "problems": ["No lines were found."]}
    return {"opening": opening, "closing": balance, "lines": lines, "problems": []}


def sheet_rows(path):
    """The rows of the first sheet of an .xls or .xlsx file."""
    if path.suffix.lower() == ".xls":
        import xlrd
        sheet = xlrd.open_workbook(path).sheet_by_index(0)
        return [sheet.row_values(i) for i in range(sheet.nrows)]
    return [list(r) for r in openpyxl.load_workbook(path, read_only=True, data_only=True).worksheets[0].iter_rows(values_only=True)]


def icici_sheet(rows):
    """True for the rows of an ICICI 'Detailed Statement' sheet."""
    return any(str(c).strip() == "DETAILED STATEMENT" for r in rows[:4] for c in r)


def parse_icici_sheet(rows):
    """parse_running_balance for the rows of an ICICI Detailed Statement sheet: the balance is the column after the deposit column (its header is
    the opening balance in the older sheets); the opening is worked back from the first line. Every line's balance must follow from the one before."""
    none = {"opening": None, "closing": None, "lines": []}
    head = next((i for i, r in enumerate(rows) if any(str(c).strip() == "S No." for c in r)), None)
    if head is None:
        return {**none, "problems": ["No balance column was found."]}
    names = [str(c or "").lower() for c in rows[head]]
    find = lambda word: next((i for i, n in enumerate(names) if word in n), None)
    cols = {"date": find("transaction date"), "text": find("remarks"), "out": find("withdrawal"), "in": find("deposit")}
    if None in cols.values():
        return {**none, "problems": ["The statement columns were not recognised."]}
    balance_col, cents = cols["in"] + 1, D("0.01")
    opening, balance, lines = None, None, []
    for r in rows[head + 1:]:
        day = _cell_date(r[cols["date"]]) if len(r) > balance_col else None
        if not day or not str(r[balance_col] or "").strip():
            continue
        out, money_in, after = (_cell_number(r[c]).quantize(cents) for c in (cols["out"], cols["in"], balance_col))
        if balance is None:
            opening = balance = after + out - money_in
        if abs(balance - out + money_in - after) > NEAR_PAISE:
            return {**none, "problems": [f"line {len(lines) + 1} ({day:%d-%m-%Y}): balance {after:,.2f} does not follow from {balance:,.2f}."]}
        lines.append((day, str(r[cols["text"]] or "")[:50], money_in or out, bool(money_in)))
        balance = after
    if not lines:
        return {**none, "problems": ["No lines were found."]}
    return {"opening": opening, "closing": balance, "lines": lines, "problems": []}


def sheet_text(path):
    """Text standing in for a sheet's first and last rows (account number, period), so a sheet is recognised and dated like a PDF."""
    lines = []
    rows = sheet_rows(path)
    for r in rows[:12] + rows[-3:]:  # the last rows carry the last date of a sheet that states no period
        cells = [str(c).strip() for c in r if c not in (None, "")]
        if cells:
            lines.append(" ".join(cells))
    return "\n".join(lines)


def read_any(path):
    """read_text for a PDF; (sheet_text, None, None) for an .xls or .xlsx file; (None, reason, None) for anything else or a file that cannot be read."""
    suffix = path.suffix.lower()
    if suffix == ".pdf":
        return read_text(path)
    if suffix not in SHEETS:
        return None, "Only PDF, xls or xlsx files.", None
    try:
        return sheet_text(path), None, None
    except Exception as error:
        return None, f"The file could not be read ({type(error).__name__}).", None


def any_text(path, key):
    """full_text for a PDF, sheet_text for a sheet."""
    return sheet_text(path) if path.suffix.lower() in SHEETS else full_text(path, key)


ICICI_ACCOUNT = re.compile(r"(?:A/C No|Account Number)\s*:\s*(\d{12})\b")


def icici_account(text):
    """The 12-digit account number of an ICICI 'Detailed Statement' (a table of lines with a running balance), or None."""
    found = ICICI_ACCOUNT.search(text)
    return found.group(1) if found and re.search(r"detailed\s+statement", text, re.I) else None


ICICI_SOA = re.compile(r"Statement of Transactions in Current Account\s+X+(\d{4})")


def icici_last4(text):
    """The last 4 digits of the account of an ICICI statement of either layout (Detailed Statement, or the scanned monthly one), or None."""
    number, soa = icici_account(text), ICICI_SOA.search(text)
    return number[-4:] if number else soa.group(1) if soa else None


def parse_icici_soa_text(text):
    """parse_running_balance for the OCR text of a scanned ICICI monthly statement. The text is noisy, so a line counts only when it carries a date,
    an amount and a balance, and the balance of every line must follow from the one before; any line that does not is reported, not guessed.
    Figures are read as their digits with the last two as paise ('1.92.951.94' is 192,951.94). The opening is the B/F line."""
    none = {"opening": None, "closing": None, "lines": []}
    body = text[ICICI_SOA.search(text).start():].split("Legends")[0]
    opening, lines, balance, bad = None, [], None, []
    for raw in body.splitlines()[1:]:
        words = [w for w in raw.split() if not re.fullmatch(r"(?i)C[rit;l]?[,)/]*|[\-/|)]+", w)]
        day = re.search(r"\b(\d\d-\d\d-\d{4})\b", raw)
        money = [i for i, w in enumerate(words) if re.fullmatch(r"[\d'.,]*\d[,.]\d\d", w)]
        if not day or not money:
            continue
        figures = [D(re.sub(r"\D", "", words[i])) / 100 for i in money]
        when = datetime.strptime(day.group(1), "%d-%m-%Y").date()
        if balance is None:  # the first dated line gives the opening balance: 'B/F' and one figure
            opening = balance = figures[-1]
        elif len(figures) < 2 or money[-1] != len(words) - 1:
            bad.append(f"{when:%d-%m-%Y}: the amount or the balance could not be read.")
        elif abs(figures[-1] - balance) != figures[-2]:
            bad.append(f"{when:%d-%m-%Y}: balance {figures[-1]:,.2f} does not follow from {balance:,.2f}.")
        else:
            lines.append((when, " ".join(w for w in words[1:money[-2]] if not re.fullmatch(r"\d\d-\d\d-\d{4}", w))[:50], figures[-2], figures[-1] > balance))
            balance = figures[-1]
    if bad:
        return {**none, "problems": bad[:1]}
    if opening is None or not lines:
        return {**none, "problems": ["No lines were found."]}
    total = re.search(r"Total\W*((?:[^\n]*\n){0,2})", body)  # 'Total: withdrawals deposits closing', which the OCR may break over two lines
    figures = [D(re.sub(r"\D", "", w)) / 100 for w in re.findall(r"[\d'.,]*\d[,.]\d\d(?!\d)", total.group(0))] if total else []
    if len(figures) < 3:
        return {**none, "problems": ["The total line of the statement could not be read, so the lines cannot be checked."]}
    out, money_in = sum(a for _, _, a, i in lines if not i), sum(a for _, _, a, i in lines if i)
    if (out, money_in, balance) != tuple(figures[:3]):
        return {**none, "problems": ["The lines read from the scan do not agree with its total line."]}
    return {"opening": opening, "closing": balance, "lines": lines, "problems": []}


def parse_icici_pdf(pdf):
    """parse_running_balance for the tables of an ICICI Detailed Statement PDF (an open pdfplumber PDF). The first table names its columns;
    later pages carry the same columns, with or without the header row."""
    rows, cols = [["Date", "Particulars", "Withdrawals", "Deposits", "Balance"]], None
    for page in pdf.pages:
        for table in page.extract_tables():
            for cells in ([(c or "").replace("\n", "") for c in row] for row in table):
                names = [c.lower() for c in cells]
                if not cells[0].isdigit() and any("balance" in n for n in names):
                    pick = lambda *words, skip="~": next((i for i, n in enumerate(names) if any(w in n for w in words) and skip not in n), None)
                    cols = [pick("date", skip="value"), pick("remarks"), pick("withdraw", "debit"), pick("deposit", "credit"), pick("balance")]
                elif cols and None not in cols and cells[0].isdigit() and len(cells) > max(cols):
                    rows.append([cells[i] for i in cols])
    return parse_running_balance(rows)


def statement_name(name):
    """(account, statement date) from a statement file name, or None.

    'FY24 HDFC CC 1356 2023 06 04.pdf' carries the day. 'FY27 M2604 HDFC CC 1356.pdf' (FY, M and year-month, account)
    carries only the month, so its date is the first of that month.
    """
    old, new = OLD_NAME.match(name), NEW_NAME.match(name)
    if old:
        day = date(int(old["y"]), int(old["m"]), int(old["d"]))
    elif new:
        day = date(2000 + int(new["yy"]), int(new["m"]), 1)
    else:
        return None
    account = (old or new)["account"]
    return None if any(word in account for word in NOT_STATEMENTS) else (account, day)


def statement_day(path):
    """The statement date: from the file name, or for a 'FY27 M2604 …' name read from 'Statement Date 04 Apr, 2026' in the PDF."""
    named = statement_name(path.name)
    if named and NEW_NAME.match(path.name) and path.suffix.lower() == ".pdf":
        try:
            with pdfplumber.open(path) as pdf:
                found = re.search(r"Statement Date\s+(\d\d \w+, \d{4})", pdf.pages[0].extract_text() or "")
            return datetime.strptime(found.group(1).replace(",", ""), "%d %b %Y").date()
        except Exception:  # a locked or odd file keeps the first of the month
            pass
    return named[1]


ENV = dotenv_values(settings.BASE_DIR / ".env")  # SOA_DIR and the statement PDF passwords
IMPORT_FOLDER = "for import"  # inside SOA_DIR: the valid, contiguous bank statements that are ready to import


def statement_paths():
    """Every file in SOA_DIR and in its 'for import' folder."""
    root = Path(ENV["SOA_DIR"])
    folders = [root] + ([root / IMPORT_FOLDER] if (root / IMPORT_FOLDER).is_dir() else [])
    return [path for folder in folders for path in sorted(folder.iterdir()) if path.is_file()]


def statement_files():
    """{(account, statement date): [file names]} for every statement file in SOA_DIR named like 'FY24 HDFC CC 1356 2023 06 04.pdf'.

    Annual, unbilled and overdue-notice files, consolidated files and files named by a date range are left out.
    """
    found = {}
    for path in statement_paths():
        named = statement_name(path.name)
        if named:
            found.setdefault((named[0], statement_day(path)), []).append(path.name)
    return found


@lru_cache(maxsize=None)
def open_password(path, first):
    """No password when the PDF opens without one; else first when it opens the PDF; else the first password in .env that does; else first."""
    for password in ["", first] + [v for k, v in ENV.items() if not k.startswith(NOT_PASSWORDS)]:
        try:
            with pdfplumber.open(path, password=password):
                return password
        except Exception:
            continue
    return first


class Statement:
    """One statement of an account: all its files (a PDF, a spreadsheet, a later copy)."""

    def __init__(self, account, day, files):
        self.account, self.day, self.files = account, day, files
        self._read = None  # read() keeps its answer: a statement is read once per object

    @property
    def period(self):
        return f"M{self.day:%y%m}"

    @classmethod
    def of_account(cls, account):
        """The statements of an account in date order, from the folder named by SOA_DIR in .env."""
        found = {}
        for path in statement_paths():
            named = statement_name(path.name)
            if named and named[0] == account and path.suffix.lower() in (".pdf", ".xls", ".xlsx", ".csv"):
                found.setdefault(statement_day(path), []).append(path)
        return [cls(account, day, sorted(files, key=lambda p: (p.suffix.lower() != ".pdf", p.name)))
                for day, files in sorted(found.items())]

    def basis(self):
        """How the statement can be checked: 'running balance' when a file has a balance column on its lines; otherwise
        'summary' when the statement has its own account summary; otherwise ''."""
        if any(has_balance_column(path, self._password(path)) for path in self.files):
            return "running balance"
        return "summary" if self.read()["summary"] else ""

    def read_balance(self):
        """{'opening', 'closing', 'lines', 'file', 'problems'} from the first csv, xlsx or pdf file whose running balance holds."""
        tried = []
        for path in sorted(self.files, key=lambda p: p.suffix.lower() == ".pdf"):
            try:
                found = read_running_balance(path, self._password(path), self.account)
            except Exception as error:
                found = {"opening": None, "closing": None, "lines": [], "problems": [f"{path.name} could not be read ({type(error).__name__})."]}
            tried.append({**found, "file": path.name})
            if not found["problems"]:
                break
        return tried[-1] if tried else {"opening": None, "closing": None, "lines": [], "file": "", "problems": ["No file with a running balance."]}

    def span(self):
        """{'first', 'last', 'opening', 'closing', 'tolerance', 'problem'}: what the statement says it starts and ends with."""
        if self.basis() == "running balance":
            read, tolerance = self.read_balance(), NEAR_PAISE
            if not read["problems"]:
                return {"first": read["lines"][0][0], "last": read["lines"][-1][0], "opening": read["opening"],
                        "closing": read["closing"], "tolerance": tolerance, "problem": ""}
            return {"problem": read["problems"][0]}
        read = self.read()
        if read["summary"] and not read["problems"]:
            dates = [line[0] for line in read["lines"]]
            return {"first": min(dates, default=None), "last": max(dates, default=None), "opening": read["summary"][0],
                    "closing": read["summary"][4], "tolerance": NEAR, "problem": ""}
        return {"problem": read["problems"][0] if read["problems"] else "No summary or running balance."}

    def _password(self, path=None):
        """The .env password of the account: HDFC_CC_3754, else the card's own (HDFC_CC_10_0453), else its kind's (KOTAK_CC, HDFC_SB).
        For a PDF that this password does not open, the first .env password that does (one file may be locked with another account's)."""
        key = self.account.upper().replace(" ", "_")
        head, _, tail = key.rpartition("_")  # an account name may be one word
        card = next((v for k, v in ENV.items() if k.startswith(head + "_") and k.endswith("_" + tail)), None)
        first = ENV.get(key) or card or ENV.get(head, "")
        return open_password(str(path), first) if path and path.suffix.lower() == ".pdf" else first

    def _read_file(self, path):
        if path.suffix.lower() == ".pdf":
            with pdfplumber.open(path, password=self._password(path)) as pdf:
                text = "\n".join(page.extract_text() or "" for page in pdf.pages)
                return parse_pdf_text(text.strip() and text or image_text(path))
        sheet = openpyxl.load_workbook(path, read_only=True, data_only=True).worksheets[0]
        return parse_sheet_rows(sheet.iter_rows(values_only=True))

    def read(self):
        """{'summary', 'lines', 'file', 'problems'}: the first file that agrees with its summary, else the last tried."""
        if self._read is None:
            self._read = self._read_files()
        return self._read

    def _read_files(self):
        tried = []
        for path in [p for p in self.files if p.suffix.lower() != ".csv"]:
            try:
                summary, lines = self._read_file(path)
            except Exception as error:  # a locked or damaged file is reported, not raised
                tried.append((path, None, [], [f"{path.name} could not be read ({type(error).__name__})."]))
                continue
            found = problems(summary, lines)
            tried.append((path, summary, lines, found))
            if not found:
                break
        if not tried:
            return {"summary": None, "lines": [], "file": "", "problems": ["No pdf or xlsx file."], "tried": []}
        path, summary, lines, found = tried[-1]
        return {"summary": summary, "lines": lines, "file": path.name, "problems": found,
                "tried": [t[0].name for t in tried]}


NOT_PASSWORDS = ("DB_", "SOA_DIR", "POSTGRES_", "DJANGO_", "SECRET")
DATE_FORMS = (  # the statement date as the PDF text shows it; the old HDFC layout has it under its header as dd/mm/yy
    (r"Statement Dates[^\n]*\n[^\n]*\n\s*\.?\s*(\d\d \w{3} \d{4})", "%d %b %Y"),  # SBI Card, a poor scan
    (r"Statement as on\s*:?\s*(\d\d/\d\d/\d{4})", "%d/%m/%Y"),  # HDFC savings
    (r"Statement\s?Date\s*:?\s*(\d\d/\d\d/\d{4})", "%d/%m/%Y"),
    (r"Statement\s?Date\s*:?\s*(\d\d \w{3}),? (\d{4})", "%d %b %Y"),
    (r"Statement\s?Date\s*(\d\d-\w{3}-\d{4})", "%d-%b-%Y"),
    (r"Statement Date[^\n]*\n[^\n]*?\b(\d\d/\d\d/\d\d)\b", "%d/%m/%y"),
    (r"(?i)\d\d ?[A-Z]{3} ?\d{4} TO (\d\d) ?([A-Z]{3}) ?(\d{4})", "%d %b %Y"),  # HSBC: the end of the statement period
    (r"for the period\s+\d\d-\d\d-\d{4} to (\d\d-\d\d-\d{4})", "%d-%m-%Y"),  # ICICI scanned monthly statement
    (r"Transaction Date To:\s*(\d{8})", "%Y%m%d"),  # ICICI detailed statement, newer layout
    (r"To\s+Statement\s+\d\d/\d\d/\d{4}\s+(\d\d/\d\d/\d{4})", "%d/%m/%Y"),  # ICICI detailed statement: the end of the period follows the download date
    (r"(?m)Statement Date\s*\n[^\n]*?(\d\d \w{3} \d{4})\s*$", "%d %b %Y"),  # SBI Card: the date is on the line below its label
    (r"StatementFrom\s*:\s*\d\d/\d\d/\d{4}\s*To\s*:\s*(\d\d/\d\d/\d{4})", "%d/%m/%Y"),  # HDFC current account: the end of the period
    (r"Statement From\s*:\s*\d\d/\d\d/\d\d\s*TO\s*:\s*(\d\d/\d\d/\d\d)\b", "%d/%m/%y"),  # HDFC savings account of one account: the end of the period
    (r"Transaction Date from\s+\d\d/\d\d/\d{4}\s+to\s+(\d\d/\d\d/\d{4})", "%d/%m/%Y"),  # ICICI detailed statement (PDF or sheet): the end of the period
    (r"Account Statement\s*\d\d \w{3} \d{4}\s*-\s*(\d\d \w{3} \d{4})", "%d %b %Y"),  # Kotak one-account statement: the end of the period
    (r"Period\s+\d\d-[A-Za-z]{3}-\d\d\s*to\s*(\d\d-[A-Za-z]{3}-\d\d)", "%d-%b-%y"),  # Kotak consolidated statement: the end of the period
    (r"Transaction Period:\s*From\s+\d\d/\d\d/\d{4}\s+To\s+(\d\d/\d\d/\d{4})", "%d/%m/%Y"),  # ICICI current account detailed statement, newest layout: the end of the period
    (r"for the period\s+[A-Za-z]+ \d{1,2}, \d{4}\s*-\s*([A-Za-z]+) (\d{1,2}), (\d{4})", "%B %d %Y"),  # ICICI savings statement: the end of the period
)
CARD_TAIL = re.compile(r"\b((?:[\dXN]{4} ?){3}(\d{4}))\b|X{4,}(\d{4})\b|\b(?:X{4} ){3}(X{2}\d{2})\b")  # 4375 46XX XXXX 3754, 414767XXXXXX2413, XXXX XXXX XXXX XX90



def image_text(path):
    """The text read from the image of a scan that has no text layer, else ''."""
    return IMAGE_TEXT.get(hashlib.sha256(path.read_bytes()).hexdigest(), "")


def read_text(path):
    """(text of the first pages, None, name of the .env key that opened it or None) of a PDF; (None, reason, None) when it cannot be read."""
    keys = [None] + [k for k in ENV if not k.startswith(NOT_PASSWORDS)]
    for key in keys:
        try:
            with pdfplumber.open(path, password=ENV[key] if key else None) as pdf:
                text = "\n".join((page.extract_text() or "") for page in pdf.pages[:3])
                return text.strip() and text or image_text(path) or text, None, key
        except Exception as error:
            if "assword" not in type(error).__name__ + str(error):
                return None, f"The file could not be read ({type(error).__name__}).", None
    return None, "No password in .env opens the file.", None


def pages_text(pdf):
    """The text of every page of an open pdfplumber PDF; a long file reports its pages (the first half of the import's bar)."""
    pages = []
    for number, page in enumerate(pdf.pages, 1):
        pages.append(page.extract_text() or "")
        if len(pdf.pages) > 5:
            progress.report(50 * number // len(pdf.pages), f"Reading page {number} of {len(pdf.pages)}")
    return "\n".join(pages)


def full_text(path, key):
    """The text of every page of a PDF opened with the .env key (None: no password)."""
    with pdfplumber.open(path, password=ENV[key] if key else None) as pdf:
        return pages_text(pdf)


FY_PERIOD = re.compile(r"Transaction Period FY (\d{4}) - (\d\d)")


def with_fy_dates(text):
    """The text with the dates of a period given as 'Transaction Period FY 2020 - 21' (ICICI Detailed Statement) added in the form its other layout prints."""
    fy = FY_PERIOD.search(text)
    return text + (f"\nTransaction Date from 01/04/{fy[1]} to 31/03/20{fy[2]}" if fy else "")


def column_dates(text):
    """The dates in the date column of the text (lines that begin with a date), oldest first."""
    found = []
    for raw in re.findall(r"(?m)^(\d{4}-\d\d-\d\d)(?= \d\d:\d\d:\d\d)", text):  # a sheet's date cell
        found.append(datetime.strptime(raw, "%Y-%m-%d").date())
    for raw in re.findall(r"(?m)^(\d\d[/-]\d\d[/-](?:\d{4}|\d\d))\b", text):
        for form in ("%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y"):
            try:
                found.append(datetime.strptime(raw, form).date())
                break
            except ValueError:
                continue
    return sorted(found)


def identify(text):
    """(statement date, [card endings]) from the text of a statement: the end of the period its summary states, else the last date of the date
    column; the date is None when the text has neither."""
    text = with_fy_dates(text)
    day = None
    for pattern, form in DATE_FORMS:
        found = re.search(pattern, text)
        if found:
            try:
                day = datetime.strptime(" ".join(g for g in found.groups()).replace(",", ""), form).date()
                break
            except ValueError:
                continue
    day = day or max(column_dates(text), default=None)
    return day, sorted({tail or xs or sbi for whole, tail, xs, sbi in CARD_TAIL.findall(text) if not whole or re.search("[XN]", whole)})


PERIOD_STARTS = (  # where a statement's text names the first day of its period
    (r"StatementFrom\s*:\s*(\d\d/\d\d/\d{4})", "%d/%m/%Y"),  # HDFC current account
    (r"Statement From\s*:\s*(\d\d/\d\d/\d\d)\b", "%d/%m/%y"),  # HDFC savings account of one account
    (r"Transaction Date From:\s*(\d{8})", "%Y%m%d"),  # ICICI detailed statement, newer layout
    (r"Period:\s*From\s*(\d\d/\d\d/\d{4})", "%d/%m/%Y"),  # ICICI detailed statement, older layout
    (r"for the period\s+(\d\d-\d\d-\d{4}) to", "%d-%m-%Y"),  # ICICI scanned monthly statement
    (r"Account Statement\s*(\d\d \w{3} \d{4})\s*-", "%d %b %Y"),  # Kotak one-account statement
    (r"Period\s+(\d\d-[A-Za-z]{3}-\d\d)\s*to", "%d-%b-%y"),  # Kotak consolidated statement
    (r"Transaction Date from\s+(\d\d/\d\d/\d{4})", "%d/%m/%Y"),  # ICICI detailed statement (PDF or sheet)
    (r"for the period\s+([A-Za-z]+ \d{1,2}, \d{4})", "%B %d, %Y"),  # ICICI savings statement
)


def statement_period(text, day):
    """(first day, last day) of the period of a statement: the last day is the statement date; the first is the start its summary states, else the
    first date of the date column, else None."""
    text = with_fy_dates(text)
    for pattern, form in PERIOD_STARTS:
        found = re.search(pattern, text)
        if found:
            try:
                return datetime.strptime(found.group(1), form).date(), day
            except ValueError:
                continue
    return min(column_dates(text), default=None), day


def card_ends(text):
    """[(first 4 digits, last 4 digits)] of the card numbers the text shows, e.g. '4617 XXXX XXXX 8957' gives ('4617', '8957')."""
    return sorted({(whole.replace(" ", "")[:4], tail) for whole, tail, _, _ in CARD_TAIL.findall(text) if tail and re.search("[XN]", whole)})
