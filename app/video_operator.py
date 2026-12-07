"""Reconcile a video entry in the isolated sandbox, without a provider call."""
import argparse
from getpass import getpass

from app.config import load_settings
from app.database import Database
from app.payments import build_payment_service


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "recover-local", "record-confirmed-refund"))
    parser.add_argument("invoice", type=int)
    args = parser.parse_args()
    settings = load_settings()
    if settings.app_env != "test" or settings.robokassa_mode != "sandbox":
        parser.exit(2, "Video reconciliation is sandbox-only.\n")
    orders = build_payment_service(settings, Database(settings.database_path)).video
    if orders is None:
        parser.exit(2, "Video sandbox does not exist.\n")
    if args.action == "status":
        row = orders.row(invoice=args.invoice)
        if row:
            print("State:", row["state"], "| paid:", bool(row["paid_at"]),
                  "| measured cost (millionths USD):", row["cost_micros"])
        else:
            parser.exit(1, "Order not found.\n")
    else:
        evidence = getpass("Proof of provider refund or confirmed non-delivery: ")
        reconcile = (orders.recover_local_result if args.action == "recover-local"
                     else orders.mark_manual_refund)
        if not reconcile(args.invoice, evidence):
            parser.exit(1, "Order cannot be reconciled in its current state.\n")
        print("Reconciled; no charge, refund or generation was submitted.")


if __name__ == "__main__":
    main()
