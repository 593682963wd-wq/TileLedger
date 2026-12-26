"""Initialize a demo or an empty store, with no default or shared passwords."""

import secrets
from pathlib import Path
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import connection, transaction
from django.utils import timezone

from apps.core.demo import DEMO_STORE_ID, SECOND_DEMO_STORE_ID
from apps.core.management.commands.seed_demo import _write_private_access
from apps.core.models import Membership, Store


class Command(BaseCommand):
    help = "Initialize the local ledger. Never replace an existing ledger or its credentials."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument(
            "--confirm-rules", action="store_true", help="Enable posting to a reviewed empty store."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if settings.LEDGER_MODE == "demo":
            if options["confirm_rules"]:
                raise CommandError("Cannot confirm a demo ledger.")
            if Store.objects.exclude(
                pk__in=[DEMO_STORE_ID, SECOND_DEMO_STORE_ID], is_demo=True
            ).exists():
                raise CommandError("Incompatible database. Use a separate Compose project.")
            day = timezone.localdate()
            call_command("seed_demo", sample_date=day)
            call_command("seed_second_store", sample_date=day)
            return
        path = Path(settings.BASE_DIR) / ".runtime" / "blank-access.json"
        created = False
        try:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_advisory_xact_lock(%s, %s)", [20261005, 7301])
                stores = list(Store.objects.select_for_update().all()[:2])
                if stores:
                    if (
                        len(stores) != 1
                        or stores[0].is_demo
                        or not stores[0].settings.get("guided_setup")
                    ):
                        raise CommandError("Incompatible database. Use a separate Compose project.")
                    if options["confirm_rules"]:
                        store = stores[0]
                        store.settings["rules_confirmed"] = True
                        store.save(update_fields=["settings"])
                        self.stdout.write("Posting enabled.")
                    return
                if options["confirm_rules"] or get_user_model().objects.exists() or path.exists():
                    raise CommandError("Empty store initialization requires a fresh installation.")
                secret = secrets.token_urlsafe(24)
                owner = get_user_model().objects.create_user(username="owner", password=secret)
                store = Store.objects.create(
                    name="我的门店",
                    is_demo=False,
                    settings={"guided_setup": True, "rules_confirmed": False},
                )
                Membership.objects.create(store=store, user=owner, role=Membership.Role.OWNER)
                _write_private_access(
                    path,
                    {
                        "accounts": [
                            {"username": owner.username, "role": "owner", "password": secret},
                        ]
                    },
                )
                created = True
        except Exception:
            if created:
                path.unlink(missing_ok=True)
            raise
