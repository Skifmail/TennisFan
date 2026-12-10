"""Предзаполнение бесплатных настроек тарифов, шаблонов планов и перенос заявок в базу CRM."""

from decimal import Decimal

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def seed_crm_and_billing_defaults(
    apps: Apps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    """Создать singleton настроек (бесплатный режим), стартовые планы и карточки CRM."""
    alias = schema_editor.connection.alias
    billing_model = apps.get_model("training", "CoachBillingSettings")
    plan_model = apps.get_model("training", "CoachTariffPlan")
    enrollment_model = apps.get_model("training", "TrainingEnrollment")
    client_model = apps.get_model("training", "TrainingCRMClient")

    billing_model.objects.using(alias).get_or_create(
        pk=1,
        defaults={
            "tariffs_enabled": False,
            "coach_cabinet_requires_tariff": False,
            "training_publish_requires_tariff": True,
            "free_active_trainings_limit": 0,
            "trial_days_for_new_coaches": 0,
        },
    )

    starter_plans = [
        {
            "slug": "free-base",
            "name": "Базовый (бесплатный)",
            "description": "Стартовый тариф: 1 активная тренировка и карточка тренера.",
            "price_monthly": Decimal("0.00"),
            "duration_days": 30,
            "price_per_training": Decimal("0.00"),
            "max_active_trainings": 1,
            "allows_profile_publication": True,
            "includes_priority_listing": False,
            "includes_crm_access": True,
            "is_default_free": True,
            "is_active": True,
            "sort_order": 10,
        },
        {
            "slug": "coach-start",
            "name": "Тренер Старт",
            "description": "До 3 активных программ тренировок и приём заявок с сайта.",
            "price_monthly": Decimal("1490.00"),
            "duration_days": 30,
            "price_per_training": Decimal("500.00"),
            "max_active_trainings": 3,
            "allows_profile_publication": True,
            "includes_priority_listing": False,
            "includes_crm_access": True,
            "is_default_free": False,
            "is_active": True,
            "sort_order": 20,
        },
        {
            "slug": "coach-pro",
            "name": "Тренер ПРО (Безлимит)",
            "description": "Безлимитное размещение тренировок и приоритет в каталоге.",
            "price_monthly": Decimal("2990.00"),
            "duration_days": 30,
            "price_per_training": Decimal("0.00"),
            "max_active_trainings": 0,
            "allows_profile_publication": True,
            "includes_priority_listing": True,
            "includes_crm_access": True,
            "is_default_free": False,
            "is_active": True,
            "sort_order": 30,
        },
    ]
    for plan_data in starter_plans:
        slug = str(plan_data["slug"])
        plan_model.objects.using(alias).get_or_create(slug=slug, defaults=plan_data)

    enrollments = list(
        enrollment_model.objects.using(alias)
        .filter(crm_client__isnull=True)
        .select_related(
            "training__coach",
            "assigned_coach",
            "requested_coach",
            "player__user",
            "desired_court",
        )
        .order_by("pk")
    )
    for enr in enrollments:
        client = None
        if enr.player_id:
            client = (
                client_model.objects.using(alias)
                .filter(player_id=enr.player_id)
                .first()
            )
        if client is None and enr.email:
            client = (
                client_model.objects.using(alias)
                .filter(email__iexact=enr.email.strip())
                .first()
            )

        if client is None:
            player = enr.player
            user = getattr(player, "user", None) if player is not None else None
            full_name = (enr.full_name or "").strip()
            if not full_name and user is not None:
                full_name = (
                    f"{user.first_name or ''} {user.last_name or ''}".strip()
                    or str(user.email or "")
                )
            full_name = (full_name or f"Клиент заявки #{enr.pk}")[:200]
            coach_id = (
                enr.assigned_coach_id
                or enr.requested_coach_id
                or (enr.training.coach_id if enr.training_id else None)
            )
            client = client_model.objects.using(alias).create(
                full_name=full_name,
                player_id=enr.player_id,
                assigned_coach_id=coach_id,
                sport=(
                    enr.training.sport
                    if enr.training_id and enr.training.sport
                    else "tennis"
                ),
                skill_level=(str(player.skill_level or "") if player else ""),
                phone=(enr.whatsapp or (user.phone if user else "") or "")[:30],
                whatsapp=(enr.whatsapp or (player.whatsapp if player else "") or "")[
                    :30
                ],
                telegram=(enr.telegram or (player.telegram if player else "") or "")[
                    :100
                ],
                max_contact=(str(player.max_contact or "")[:500] if player else ""),
                email=(enr.email or (user.email if user else "") or ""),
                city=(
                    (player.city if player and player.city else "")
                    or (enr.training.city if enr.training_id else "")
                )[:100],
                preferred_court_id=enr.desired_court_id,
                source="site",
                source_details=(enr.training.title[:200] if enr.training_id else ""),
                status=(
                    "active"
                    if enr.status == "completed"
                    else ("trial" if enr.status == "confirmed" else "lead")
                ),
                last_contacted_at=enr.contacted_at,
                notes=(enr.message or ""),
            )
        enr.crm_client_id = client.pk
        enr.save(update_fields=["crm_client"])


class Migration(migrations.Migration):
    dependencies = [("training", "0028_training_crm_and_billing")]
    operations = [
        migrations.RunPython(seed_crm_and_billing_defaults, migrations.RunPython.noop)
    ]
