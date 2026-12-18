"""Private maintenance CLI for a verified administrator on a trusted host."""

import argparse
import getpass
import json
import sys
import warnings

from fastapi import HTTPException

from app.core.config import get_settings
from app.db.session import maintenance_sql_limits
from app.services import operator_credit as credit
from app.services import source_recovery as sources
from app.services import legacy_reconciliation as legacy
from app.services import vector_maintenance as vectors
from app.services.operator_access import Operator, OperatorDenied, diagnostic


class _OperatorParser(argparse.ArgumentParser):
    def error(self, message):
        self.exit(2, "Invalid operator arguments. Use --help.\n")


def _parser():
    parser = _OperatorParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("credit-preview", "credit-apply", "vector-preview", "vector-apply", "source-preview", "source-apply", "legacy-preview", "legacy-apply"):
        command = commands.add_parser(name)
        command.add_argument("--owner", required=True)
        if name.startswith(("credit", "legacy")):
            command.add_argument("--reservation", required=True)
        elif name.startswith("source"):
            command.add_argument("--project", required=True)
            command.add_argument("--slot", required=True, choices=("content_1", "content_2"))
        else:
            command.add_argument("--project", required=True)
            command.add_argument("--job", required=True)
            command.add_argument("--generation", required=True, type=int)
            command.add_argument("--namespace", required=True)
        if name in {"source-apply", "legacy-apply"}:
            command.add_argument("--confirm", required=True, choices=[sources.ACTION if name == "source-apply" else legacy.ACTION])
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


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        if not sys.stdin.isatty():
            raise OperatorDenied("INTERACTIVE_OPERATOR_TERMINAL_REQUIRED")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            bearer = getpass.getpass("Verified administrator access token: ")
            if args.command == "source-apply":
                preview = getpass.getpass("Signed source recovery preview: ")
            elif args.command == "legacy-apply":
                preview = getpass.getpass("Signed legacy closure preview: ")
        with maintenance_sql_limits():
            operator = Operator.authenticate(bearer)
            if args.command == "credit-preview":
                result = credit.preview_credit(operator, args.reservation, args.owner)
            elif args.command == "credit-apply":
                result = credit.apply_credit(operator, args.reservation, args.owner, args.preview,
                                             action=args.resolution, confirmation=args.confirm, reason=args.reason)
            elif args.command == "source-preview":
                result = sources.preview_source(operator, args.owner, args.project, args.slot, get_settings())
            elif args.command == "source-apply":
                result = sources.apply_source(operator, args.owner, args.project, args.slot, preview,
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
    except HTTPException as exc:
        diagnostic("OPERATOR_AUTHENTICATION_REJECTED", exc=exc)
        print(json.dumps({"error": "OPERATOR_AUTHENTICATION_REJECTED"}), file=sys.stderr)
        return 2
    except Exception as exc:
        diagnostic("OPERATOR_TRANSACTION_FAILED", exc=exc)
        print(json.dumps({"error": "OPERATOR_TRANSACTION_FAILED"}), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
