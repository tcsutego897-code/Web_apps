import argparse
import getpass
import sys

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from app.database import get_engine
from app.models import MfaChallenge, MfaRecoveryCode, User, UserMfaCredential
from app.security import hash_password, verify_password
from app.services.audit import record_audit_event


def create_user(email: str, role: str) -> int:
    password = getpass.getpass("Password (12-1024 characters): ")
    confirmation = getpass.getpass("Confirm password: ")
    if password != confirmation:
        print("Passwords do not match.", file=sys.stderr)
        return 1

    try:
        password_hash = hash_password(password)
    except ValueError as error:
        print(str(error), file=sys.stderr)
        return 1

    try:
        with Session(get_engine()) as session:
            session.add(
                User(
                    email=email,
                    password_hash=password_hash,
                    role=role,
                )
            )
            session.commit()
    except IntegrityError:
        print("That email address is already registered.", file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print(
            "The database operation failed. Check the database configuration.",
            file=sys.stderr,
        )
        return 1

    print(f"Created {role} account for {email.strip().casefold()}.")
    return 0


def reset_admin_mfa(operator_email: str, target_email: str) -> int:
    normalized_operator_email = operator_email.strip().casefold()
    normalized_target_email = target_email.strip().casefold()
    if not normalized_operator_email or not normalized_target_email:
        print("Operator and target email addresses are required.", file=sys.stderr)
        return 1

    operator_password = getpass.getpass("Operator administrator password: ")
    confirmation = input(
        f"Confirm the target administrator email ({normalized_target_email}): "
    )
    if confirmation.strip().casefold() != normalized_target_email:
        print("The target email confirmation did not match.", file=sys.stderr)
        return 1

    try:
        with Session(get_engine()) as session:
            operator = session.scalar(
                select(User).where(
                    User.email == normalized_operator_email,
                    User.role == "admin",
                    User.is_active.is_(True),
                )
            )
            target = session.scalar(
                select(User).where(
                    User.email == normalized_target_email,
                    User.role == "admin",
                    User.is_active.is_(True),
                )
            )
            if (
                operator is None
                or target is None
                or not verify_password(operator_password, operator.password_hash)
            ):
                print(
                    "The administrator could not be verified.",
                    file=sys.stderr,
                )
                return 1

            session.execute(
                delete(MfaChallenge).where(MfaChallenge.user_id == target.id)
            )
            session.execute(
                delete(MfaRecoveryCode).where(
                    MfaRecoveryCode.user_id == target.id
                )
            )
            session.execute(
                delete(UserMfaCredential).where(
                    UserMfaCredential.user_id == target.id
                )
            )
            record_audit_event(
                session,
                action="mfa.operator_reset",
                result="success",
                actor_id=operator.id,
                target_type="user",
                target_id=target.id,
            )
            session.commit()
    except SQLAlchemyError:
        print(
            "The database operation failed; MFA state was not changed.",
            file=sys.stderr,
        )
        return 1

    print(
        "MFA was reset. The target administrator must enroll MFA at next login."
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage Akashic Record accounts.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    create_parser = subparsers.add_parser(
        "create-user",
        help="Create a viewer or importer account.",
    )
    create_parser.add_argument("--email", required=True)
    create_parser.add_argument(
        "--role",
        choices=("viewer", "importer"),
        required=True,
    )
    admin_parser = subparsers.add_parser(
        "create-admin",
        help="Create an administrator account.",
    )
    admin_parser.add_argument("--email", required=True)
    mfa_reset_parser = subparsers.add_parser(
        "reset-admin-mfa",
        help="Reset MFA for an administrator after out-of-band identity verification.",
    )
    mfa_reset_parser.add_argument("--operator-email", required=True)
    mfa_reset_parser.add_argument("--target-email", required=True)
    arguments = parser.parse_args()

    if arguments.command == "create-admin":
        if not arguments.email.strip() or len(arguments.email) > 320:
            parser.error("email must contain 1 to 320 characters")
        return create_user(arguments.email, "admin")
    if arguments.command == "create-user":
        if not arguments.email.strip() or len(arguments.email) > 320:
            parser.error("email must contain 1 to 320 characters")
        return create_user(arguments.email, arguments.role)
    if (
        len(arguments.operator_email) > 320
        or len(arguments.target_email) > 320
        or not arguments.operator_email.strip()
        or not arguments.target_email.strip()
    ):
        parser.error("operator and target emails must contain 1 to 320 characters")
    return reset_admin_mfa(arguments.operator_email, arguments.target_email)


if __name__ == "__main__":
    raise SystemExit(main())
