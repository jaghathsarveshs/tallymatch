"""A small, in-memory receipt checker (first, non-AI version)."""

from __future__ import annotations

import csv
import io
import json
import os
from datetime import datetime, date
from decimal import Decimal, InvalidOperation

from flask import Flask, render_template, request
from dotenv import load_dotenv
from openai import OpenAI

app = Flask(__name__)
load_dotenv()  # Reads a local .env file if present; .env is excluded from Git.

DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%m/%d/%Y")


def parse_date(value: str) -> date:
    """Accept a few common CSV date formats and return a real date."""
    for date_format in DATE_FORMATS:
        try:
            return datetime.strptime(value.strip(), date_format).date()
        except ValueError:
            continue
    raise ValueError("use YYYY-MM-DD, DD/MM/YYYY, or MM/DD/YYYY")


def parse_amount(value: str) -> Decimal:
    """Read amounts such as $12.50, -12.50, or 1,200.00."""
    cleaned = value.strip().replace("$", "").replace(",", "")
    try:
        return Decimal(cleaned)
    except InvalidOperation as exc:
        raise ValueError("must be a number, such as 12.50") from exc


def read_csv(upload, required_columns: set[str], label: str) -> list[dict]:
    if not upload or not upload.filename:
        raise ValueError(f"Please choose a {label} CSV file.")
    if not upload.filename.lower().endswith(".csv"):
        raise ValueError(f"The {label} file must be a CSV.")

    try:
        text = upload.read().decode("utf-8-sig")
        reader = csv.DictReader(io.StringIO(text))
    except UnicodeDecodeError as exc:
        raise ValueError(f"The {label} file must be saved as UTF-8 CSV.") from exc

    if not reader.fieldnames:
        raise ValueError(f"The {label} file has no header row.")
    columns = {column.strip().lower() for column in reader.fieldnames}
    missing = required_columns - columns
    if missing:
        raise ValueError(f"The {label} CSV is missing: {', '.join(sorted(missing))}.")

    rows = []
    for number, raw_row in enumerate(reader, start=2):
        row = {(key or "").strip().lower(): (value or "").strip() for key, value in raw_row.items()}
        if not any(row.values()):
            continue
        try:
            row["parsed_date"] = parse_date(row["date"])
            row["parsed_amount"] = parse_amount(row["amount"])
        except (KeyError, ValueError) as exc:
            raise ValueError(f"{label.title()} row {number}: {exc}") from exc
        row["id"] = f"{label[:1]}{number}"
        rows.append(row)
    return rows


def format_money(amount: Decimal) -> str:
    return f"${amount:,.2f}"


def match_transactions(transactions: list[dict], receipts: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """Greedily pair exact amounts with the nearest receipt date (within 3 days)."""
    unused_receipts = set(range(len(receipts)))
    results = []

    for transaction in transactions:
        candidates = []
        for receipt_index in unused_receipts:
            receipt = receipts[receipt_index]
            # Statements commonly record spending as a negative number; receipts are positive.
            amount_difference = abs(abs(transaction["parsed_amount"]) - abs(receipt["parsed_amount"]))
            days_apart = abs((transaction["parsed_date"] - receipt["parsed_date"]).days)
            if amount_difference <= Decimal("0.01") and days_apart <= 3:
                candidates.append((days_apart, receipt_index))

        if candidates:
            _, receipt_index = min(candidates)
            unused_receipts.remove(receipt_index)
            receipt = receipts[receipt_index]
            transaction["matched"] = True
            results.append({
                "status": "Matched",
                "transaction": transaction,
                "receipt": receipt,
                "reason": "The date and amount match.",
            })
        else:
            results.append({
                "status": "Needs review",
                "transaction": transaction,
                "receipt": None,
                "reason": "This charge has no receipt with the same amount within three days.",
            })

    for receipt_index in sorted(unused_receipts):
        receipt = receipts[receipt_index]
        results.append({
            "status": "Needs review",
            "transaction": None,
            "receipt": receipt,
            "reason": "This receipt has no matching bank transaction.",
        })
    return results, [transaction for transaction in transactions if not transaction.get("matched")], [receipts[index] for index in unused_receipts]


def item_for_ai(row: dict, item_type: str) -> dict:
    """Send only the fields needed for matching to the model, never an API key."""
    return {
        "id": row["id"],
        "type": item_type,
        "date": row["date"],
        "name": row["description"] if item_type == "transaction" else row["vendor"],
        "amount": str(abs(row["parsed_amount"])),
    }


def matched_pair_for_ai(row: dict) -> dict:
    """Provide exact-match context without asking the model to review it again."""
    return {
        "transaction": item_for_ai(row["transaction"], "transaction"),
        "receipt": item_for_ai(row["receipt"], "receipt"),
    }


def ai_review(unmatched_transactions: list[dict], unmatched_receipts: list[dict], matched_pairs: list[dict], api_key: str, base_url: str | None = None) -> dict[str, str]:
    """Make one model request covering every leftover item and return reasons by item id."""
    items = [item_for_ai(row, "transaction") for row in unmatched_transactions]
    items += [item_for_ai(row, "receipt") for row in unmatched_receipts]
    if not items:
        return {}

    if not api_key:
        return {
            item["id"]: f"AI review was skipped because no API key was supplied; this {item['type']} has no exact date-and-amount match."
            for item in items
        }

    schema = {
        "type": "object",
        "properties": {
            "findings": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "item_id": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["item_id", "reason"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["findings"],
        "additionalProperties": False,
    }
    instructions = """You reconcile bank transactions and receipts. Review ALL items together and return exactly one finding for every item ID. Each reason must be one plain-English sentence, name the compared receipt or transaction (using its name and date), and be specific. Identify likely near-matches due to a tip, fee, or partial refund; identify likely duplicate bank charges where the same vendor/amount repeats with only one receipt; otherwise say the item is genuinely unexplained. You are also given transactions already matched to receipts elsewhere. They are background context only, not items needing findings. If an unexplained transaction has the same vendor and amount as one of those already-matched transactions on the same or a nearby date, it is a likely duplicate charge: say so specifically instead of calling it genuinely unexplained. Do not invent data or claim certainty."""
    client_options = {"api_key": api_key}
    if base_url:
        client_options["base_url"] = base_url
    response = OpenAI(**client_options).responses.create(
        model="gpt-5.6-luna",
        instructions=instructions,
        input=json.dumps({"items": items, "already_matched_pairs": matched_pairs}),
        text={"format": {"type": "json_schema", "name": "receipt_review", "strict": True, "schema": schema}},
    )
    payload = json.loads(response.output_text)
    valid_ids = {item["id"] for item in items}
    reasons = {}
    for finding in payload.get("findings", []):
        item_id = finding.get("item_id")
        reason = finding.get("reason")
        if item_id in valid_ids and isinstance(reason, str) and reason.strip():
            reasons[item_id] = reason.strip()
    return reasons


def apply_ai_reasons(results: list[dict], unmatched_transactions: list[dict], unmatched_receipts: list[dict], api_key: str, base_url: str | None = None) -> str | None:
    """Replace provisional review text without failing the useful exact-match result."""
    try:
        matched_pairs = [matched_pair_for_ai(row) for row in results if row["status"] == "Matched"]
        reasons = ai_review(unmatched_transactions, unmatched_receipts, matched_pairs, api_key, base_url)
    except Exception:
        return "AI review could not be completed, so the exact-match results are shown without AI conclusions."

    for row in results:
        source = row["transaction"] or row["receipt"]
        if row["status"] == "Needs review" and source["id"] in reasons:
            row["reason"] = reasons[source["id"]]
    return None


@app.template_filter("money")
def money_filter(amount):
    return format_money(amount) if amount is not None else "—"


@app.route("/", methods=["GET", "POST"])
def index():
    results = None
    error = None
    ai_notice = None
    if request.method == "POST":
        try:
            transactions = read_csv(request.files.get("statement"), {"date", "description", "amount"}, "bank statement")
            receipts = read_csv(request.files.get("receipts"), {"date", "vendor", "amount"}, "receipts")
            results, unmatched_transactions, unmatched_receipts = match_transactions(transactions, receipts)
            # A pasted key is used only for this request and always uses OpenAI's normal endpoint.
            pasted_api_key = request.form.get("api_key", "").strip()
            api_key = pasted_api_key or os.getenv("OPENAI_API_KEY", "")
            base_url = None if pasted_api_key else os.getenv("OPENAI_BASE_URL")
            ai_notice = apply_ai_reasons(results, unmatched_transactions, unmatched_receipts, api_key, base_url)
        except ValueError as exc:
            error = str(exc)

    summary = None
    if results is not None:
        summary = {
            "matched": sum(row["status"] == "Matched" for row in results),
            "review": sum(row["status"] == "Needs review" for row in results),
        }
    return render_template("index.html", results=results, error=error, ai_notice=ai_notice, summary=summary)


if __name__ == "__main__":
    app.run(debug=True)
