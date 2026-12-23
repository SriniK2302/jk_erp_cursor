"""Preview rows for bank_transactions_source read from a bank or card statement file (PDF, Excel, CSV).

debit = money into the account (books' side), as the rows already in the table.
"""
from collections import Counter
from datetime import date
from pathlib import Path

from gl.bank_transactions.models import BankTransactionSource

from .statements import Statement


def read_statement_lines(path: Path, source_ac: str) -> tuple[list, float | None, list]:
    """(lines, opening, problems): lines are (date, narration, amount, is_money_in)."""
    statement = Statement(source_ac, date.today(), [path])
    running = statement.read_balance()
    if not running["problems"]:
        return running["lines"], running["opening"], []
    other = statement.read()
    if not other["problems"]:
        return other["lines"], None, []
    return [], None, running["problems"] + other["problems"]


def build_rows(lines: list, opening, source_ac: str, existing: Counter) -> list[dict]:
    """Rows not yet in the table; existing counts the table's rows by (date, debit, credit)."""
    rows, balance, existing = [], opening, Counter(existing)
    for day, narration, amount, money_in in lines:
        debit, credit = (float(amount), 0.0) if money_in else (0.0, float(amount))
        if balance is not None:
            balance += amount if money_in else -amount
        if existing[(day, debit, credit)] > 0:
            existing[(day, debit, credit)] -= 1
            continue
        rows.append({
            "tran_date": day.isoformat(), "value_date": day.isoformat(), "narration": narration,
            "debit": debit, "credit": credit, "reference": "",
            "closing_balance": None if balance is None else float(balance), "source_ac": source_ac,
        })
    return rows


def orchestrate_statement_preview(path: Path, source_ac: str) -> dict:
    lines, opening, problems = read_statement_lines(path, source_ac)
    if problems:
        return {"ok": False, "stage": "read_statement", "message": " ".join(problems)}
    existing = Counter(
        (day, debit or 0.0, credit or 0.0)
        for day, debit, credit in BankTransactionSource.objects.filter(source_ac_id=source_ac)
        .values_list("tran_date", "debit", "credit")
    )
    rows = build_rows(lines, opening, source_ac, existing)
    return {
        "ok": True, "stage": "preview_dataset",
        "message": f"Preview ready. {len(lines) - len(rows)} line(s) already imported are left out.",
        "rows": rows, "total_count": len(lines), "match_count": len(rows),
    }
