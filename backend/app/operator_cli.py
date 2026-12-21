"""Private maintenance CLI for a verified administrator on a trusted host."""

import argparse
import getpass
import json
import os
from secrets import token_bytes
import sys
import warnings

from fastapi import HTTPException

from app.core.config import get_settings
from app.core.failures import OperationalHTTPError
from app.core.identity import IdentityRejected
from app.db.session import maintenance_sql_limits
from app.services import operator_credit as credit
from app.services import operator_provider as provider
from app.services import source_recovery as sources
from app.services import legacy_reconciliation as legacy
from app.services import vector_maintenance as vectors
from app.services.operator_access import Operator, OperatorDenied, canonical_id, diagnostic


class _OperatorParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid operator arguments. Use --help.\n")


def _parser():
    parser = _OperatorParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("credit-preview", "credit-apply", "vector-preview", "vector-apply", "source-preview", "source-apply",
                 "legacy-preview", "legacy-apply", "legacy-recover", "provider-outcome-preview", "provider-outcome-apply"):
        command = commands.add_parser(name)
        command.add_argument("--owner", required=True)
        if name.startswith(("credit", "legacy")):
            command.add_argument("--reservation", required=True)
        elif name.startswith("provider-outcome"):
            command.add_argument("--reservation", required=True)
            command.add_argument("--operation", required=True)
            if name.endswith("preview"):
                command.add_argument("--evidence-file", required=True)
        elif name.startswith("source"):
            command.add_argument("--project", required=True)
            command.add_argument("--slot", required=True, choices=("content_1", "content_2"))
            command.add_argument("--uncertain-operation")
        else:
            command.add_argument("--project", required=True)
            command.add_argument("--job", required=True)
            command.add_argument("--generation", required=True, type=int)
            command.add_argument("--namespace", required=True)
        if name in {"source-apply", "legacy-apply"}:
            choices = [sources.ACTION, sources.UNCERTAIN_ACTION] if name == "source-apply" else [legacy.ACTION]
            command.add_argument("--confirm", required=True, choices=choices)
        elif name == "provider-outcome-apply":
            command.add_argument("--confirm", required=True, choices=[provider.ACTION])
        elif name.endswith("apply"):
            command.add_argument("--preview", required=True)
            command.add_argument("--confirm", required=True,
                                 choices=[credit.ACTION if name.startswith("credit") else vectors.ACTION])
        if name == "credit-apply":
            command.add_argument("--resolution", required=True, choices=[credit.ACTION])
            command.add_argument("--reason", required=True, choices=[credit.REASON])
        if name == "vector-preview":
            command.add_argument("--offset")
    return parser


def _provider_evidence(path):
    try:
        with open(path, "rb") as evidence:
            data = evidence.read(8193)
        if len(data) > 8192:
            raise ValueError
        return json.loads(data)
    except (OSError, ValueError, RecursionError):
        raise OperatorDenied("EXTERNAL_EVIDENCE_FILE_INVALID") from None


def _recover_legacy(args):
    from app.services.operator_browser import sign_in

    owner, reservation = canonical_id(args.owner), canonical_id(args.reservation)
    try:
        settings = get_settings()
    except ValueError:
        raise OperatorDenied("OPERATOR_LOCAL_CONFIGURATION_INVALID") from None
    operator = Operator.authenticate(sign_in(settings, os.environ.get("NEXT_PUBLIC_SUPABASE_PUBLISHABLE_KEY", "")),
                                     preview_key=token_bytes(32))
    if operator.principal.user_id != owner:
        raise OperatorDenied("OPERATOR_OWNER_MISMATCH")

    review = legacy.preview_legacy(operator, owner, reservation)
    evidence = review["evidence"]
    print(json.dumps({
        "action": review["action"], "eligible": review["eligible"], "reason": review["reason"],
        "already_resolved": review["already_resolved"], "expires_at": review.get("expires_at"),
        "target": review["target"], "project_id": evidence["project_id"], "job_id": evidence["job_id"],
        "completed_at": evidence["completed_at"], "reservation_event_id": evidence["reservation_event_id"],
        "outboxes": evidence["outboxes"], "expected_credit_delta": 0,
        "operations": [{
            **{key: row[key] for key in ("operation_id", "slot", "kind", "state", "source_identity_verified",
                                         "historical_events_verified", "ceiling_usd")},
            "event_ids": [event["id"] for event in row["events"]],
        } for row in evidence["operations"]],
    }, indent=2))
    if not review["eligible"]:
        return 2
    if not review["already_resolved"]:
        confirmation = input(f"Type {legacy.ACTION} to close the legacy history, or press Enter to stop. ")
        if confirmation != legacy.ACTION:
            return 0
        result = legacy.apply_legacy(operator, owner, reservation, review["preview"], confirmation=confirmation)
        print(json.dumps(result, indent=2))
    if input("Type review_credit to preview the separate credit decision, or press Enter to finish. ") != "review_credit":
        return 0

    credit_review = credit.preview_credit(operator, reservation, owner)
    state = credit_review["state"]
    print(json.dumps({
        **{key: credit_review[key] for key in ("action", "permitted", "reason", "expected_credit_delta",
                                             "provider_capacity_delta", "provider_unit_delta", "monetary_budget_delta_usd")},
        "expires_at": credit_review.get("expires_at"), "reservation_id": state["reservation_id"],
        "job_id": state["job_id"], "entitlement": state["entitlement"], "remaining_exposure": state["remaining_exposure"],
    }, indent=2))
    if credit_review["permitted"]:
        confirmation = input(f"Type {credit.ACTION} to release the held credit, or press Enter to finish. ")
        if confirmation == credit.ACTION:
            result = credit.apply_credit(operator, reservation, owner, credit_review["preview"], action=credit.ACTION,
                                         confirmation=confirmation, reason=credit.REASON)
            print(json.dumps(result, indent=2))
    return 0


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        if not sys.stdin.isatty():
            raise OperatorDenied("INTERACTIVE_OPERATOR_TERMINAL_REQUIRED")
        if args.command == "legacy-recover":
            with maintenance_sql_limits():
                try:
                    return _recover_legacy(args)
                except (EOFError, KeyboardInterrupt):
                    print("Operator session ended. Any prior audit records remain available.", file=sys.stderr)
                    return 2
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            bearer = getpass.getpass("Verified administrator access token: ")
            if args.command == "source-apply":
                preview = getpass.getpass("Signed source recovery preview: ")
            elif args.command == "legacy-apply":
                preview = getpass.getpass("Signed legacy closure preview: ")
            elif args.command == "provider-outcome-apply":
                preview = getpass.getpass("Signed provider outcome preview: ")
        with maintenance_sql_limits():
            operator = Operator.authenticate(bearer)
            if args.command == "credit-preview":
                result = credit.preview_credit(operator, args.reservation, args.owner)
            elif args.command == "credit-apply":
                result = credit.apply_credit(operator, args.reservation, args.owner, args.preview,
                                             action=args.resolution, confirmation=args.confirm, reason=args.reason)
            elif args.command == "source-preview":
                uncertainty = {"uncertain_operation": args.uncertain_operation} if args.uncertain_operation else {}
                result = sources.preview_source(operator, args.owner, args.project, args.slot, get_settings(), **uncertainty)
            elif args.command == "source-apply":
                uncertainty = {"uncertain_operation": args.uncertain_operation} if args.uncertain_operation else {}
                result = sources.apply_source(operator, args.owner, args.project, args.slot, preview,
                                              confirmation=args.confirm, settings=get_settings(), **uncertainty)
            elif args.command == "provider-outcome-preview":
                result = provider.preview_outcome(operator, args.owner, args.reservation, args.operation,
                                                  _provider_evidence(args.evidence_file), get_settings())
            elif args.command == "provider-outcome-apply":
                result = provider.apply_outcome(operator, args.owner, args.reservation, args.operation, preview,
                                               confirmation=args.confirm, settings=get_settings())
            elif args.command == "legacy-preview":
                result = legacy.preview_legacy(operator, args.owner, args.reservation)
            elif args.command == "legacy-apply":
                result = legacy.apply_legacy(operator, args.owner, args.reservation, preview, confirmation=args.confirm)
            else:
                scope = (args.owner, args.project, args.job, args.generation, args.namespace)
                if args.command == "vector-preview":
                    result = vectors.preview_vectors(operator, *scope, offset=args.offset)
                else:
                    result = vectors.apply_vectors(operator, *scope, args.preview, confirmation=args.confirm)
        print(json.dumps(result, indent=2))
        return 1 if args.command == "vector-apply" and result["status"] != "confirmed_absent" else 0
    except OperatorDenied as exc:
        diagnostic(str(exc), exc=exc)
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    except Exception as exc:
        if isinstance(exc, IdentityRejected):
            stage, reason = exc.stage, exc.reason
        elif isinstance(exc, OperationalHTTPError) and exc.failure.code == "AUTH_VERIFICATION_UNAVAILABLE":
            stage, reason = exc.failure.stage, "verification_keys_unavailable"
        elif isinstance(exc, HTTPException):
            stage, reason = "authentication", "authentication_rejected"
        else:
            diagnostic("OPERATOR_TRANSACTION_FAILED", exc=exc)
            print(json.dumps({"error": "OPERATOR_TRANSACTION_FAILED"}), file=sys.stderr)
            return 1
        code = "OPERATOR_AUTHENTICATION_REJECTED"
        facts = {"stage": stage, "reason": reason, "http_status": exc.status_code}
        diagnostic(code, exc=exc, **facts)
        print(json.dumps({"error": code, **facts}), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
