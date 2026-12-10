"""Reconcile a video entry locally, without a provider call."""
import argparse
import hashlib
from getpass import getpass
from pathlib import Path

from app.config import load_settings
from app.database import Database
from app.payments import build_payment_service
from app.video_orders import normalized_source


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "recover-local", "record-confirmed-refund", "source-digest"))
    parser.add_argument("target", help="Invoice number or private source file for source-digest")
    args = parser.parse_args()
    if args.action == "source-digest":
        try:
            print(hashlib.sha256(normalized_source(Path(args.target))).hexdigest())
        except (OSError, ValueError):
            parser.exit(2, "Unable to read or normalize the source.\n")
        return
    try:
        invoice = int(args.target)
    except ValueError:
        parser.exit(2, "An invoice number is required.\n")
    settings = load_settings()
    orders = build_payment_service(settings, Database(settings.database_path)).video
    if orders is None:
        parser.exit(2, "No video checkout for this environment.\n")
    if args.action == "status":
        row = orders.row(invoice=invoice)
        if row:
            print("State:", row["state"], "| paid:", bool(row["paid_at"]),
                  "| measured cost (millionths USD):", row["cost_micros"])
        else:
            parser.exit(1, "Order not found.\n")
    else:
        evidence = getpass("Proof of provider refund or confirmed non-delivery: ")
        reconcile = (orders.recover_local_result if args.action == "recover-local"
                     else orders.mark_manual_refund)
        if not reconcile(invoice, evidence):
            parser.exit(1, "Order cannot be reconciled in its current state.\n")
        print("Reconciled; no charge, refund or generation was submitted.")


if __name__ == "__main__":
    main()
