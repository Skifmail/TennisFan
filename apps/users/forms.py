"""
User forms.
"""

import logging
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import TYPE_CHECKING, Any, cast

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.core.contact_utils import normalize_max_contact, normalize_phone
from apps.core.countries import (
    COUNTRY_CHOICES,
    DEFAULT_COUNTRY_CODE,
    normalize_country_code,
)

from .age import registration_age_error
from .models import Player

if TYPE_CHECKING:
    pass

User = get_user_model()
logger = logging.getLogger(__name__)

NTRP_MIN = Decimal("1.50")
NTRP_MAX = Decimal("7.00")
DUPLICATE_EMAIL_MESSAGE = (
    "Пользователь с таким email уже зарегистрирован. "
    "Войдите в аккаунт или воспользуйтесь восстановлением пароля."
)


class EmailAuthenticationForm(AuthenticationForm):
    """Форма входа с нормализацией email без учета регистра."""

    def clean_username(self) -> str:
        username = (self.cleaned_data.get("username") or "").strip().lower()
        return username


class NtrpDecimalField(forms.DecimalField):
    """Поле NTRP, принимающее и точку, и запятую в качестве разделителя."""

    def to_python(self, value: object) -> Decimal | None:
        """Привести ввод к Decimal, заменив запятую на точку.

        Args:
            value: Сырое значение из формы.

        Returns:
            Decimal | None: Разобранное число или None для пустого значения.
        """
        if isinstance(value, str):
            value = value.strip().replace(",", ".")
        result: Decimal | None = super().to_python(value)
        return result


class UserRegistrationForm(forms.ModelForm):
    """Упрощённая форма регистрации: имя, фамилия, телефон, email, дата рождения, тест уровня силы."""

    first_name = forms.CharField(
        label="Имя *",
        max_length=150,
        required=True,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Ваше имя"}
        ),
    )
    last_name = forms.CharField(
        label="Фамилия *",
        max_length=150,
        required=True,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Ваша фамилия"}
        ),
    )
    phone = forms.CharField(
        label="Телефон *",
        required=True,
        max_length=20,
        widget=forms.TextInput(
            attrs={
                "class": "form-control js-phone-input",
                "placeholder": "Номер телефона",
                "autocomplete": "tel",
                "inputmode": "tel",
            }
        ),
        help_text=(
            "Выберите страну в списке и укажите номер телефона. "
            "Например: +7 999 123-45-67."
        ),
    )
    email = forms.EmailField(
        label="Email *",
        widget=forms.EmailInput(
            attrs={
                "class": "form-control",
                "autocomplete": "email",
                "placeholder": "you@example.com",
            }
        ),
        help_text="На этот адрес придёт письмо для подтверждения аккаунта.",
    )
    country = forms.ChoiceField(
        label="Страна *",
        choices=COUNTRY_CHOICES,
        initial=DEFAULT_COUNTRY_CODE,
        required=False,
        error_messages={
            "invalid_choice": "Выберите страну из списка.",
        },
        widget=forms.Select(
            attrs={
                "class": "form-control js-country-select",
                "data-sync-phone": "#id_phone",
            }
        ),
    )
    city = forms.CharField(
        label="Населённый пункт *",
        required=True,
        max_length=100,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "Один населённый пункт, например Раменское",
            }
        ),
        help_text="Укажите один населённый пункт — по нему подбираются турниры рядом.",
    )
    birth_date = forms.DateField(
        label="Дата рождения *",
        required=True,
        input_formats=["%Y-%m-%d"],
        error_messages={"required": "Укажите дату рождения."},
        widget=forms.DateInput(
            attrs={
                "type": "date",
                "class": "form-control",
                "autocomplete": "bday",
            }
        ),
        help_text="Регистрация доступна с 14 лет. До 14 лет игроки регистрируются через профиль родителя.",
    )
    ntrp_level = NtrpDecimalField(
        label="Уровень силы (NTRP)",
        required=False,
        widget=forms.NumberInput(
            attrs={
                "id": "id_ntrp_level",
                "class": "form-control",
                "min": "1.5",
                "max": "7",
                "step": "0.01",
                "inputmode": "decimal",
                "placeholder": "например 3.75",
            }
        ),
        help_text=(
            "Число от 1.50 до 7.00. Можно с точкой или запятой: 3.75 или 3,75. "
            "Ориентир: 1.5–2.5 — новичок, 3.0–3.5 — уверенный любитель, "
            "4.0–4.5 — сильный любитель, 5.0 и выше — соревновательный уровень."
        ),
    )
    password = forms.CharField(
        label="Пароль *",
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                "class": "form-control",
                "minlength": 10,
                "autocomplete": "new-password",
                "placeholder": "Минимум 10 символов",
            }
        ),
        help_text="Минимум 10 символов. Не используйте только цифры и простые пароли вроде 1234567890.",
    )
    password_confirm = forms.CharField(
        label="Подтвердите пароль *",
        strip=False,
        widget=forms.PasswordInput(
            attrs={
                "class": "form-control",
                "minlength": 10,
                "autocomplete": "new-password",
                "placeholder": "Повторите пароль",
            }
        ),
    )
    ntrp_quiz_payload = forms.CharField(
        label="",
        required=False,
        widget=forms.HiddenInput(),
    )
    agree_legal = forms.BooleanField(
        required=True,
        label="",
        widget=forms.CheckboxInput(attrs={"class": "form-checkbox"}),
    )
    agree_terms = forms.BooleanField(
        required=True,
        label="Пользовательское соглашение",
        widget=forms.CheckboxInput(attrs={"class": "form-checkbox"}),
        error_messages={"required": "Примите пользовательское соглашение."},
    )

    class Meta:
        model = User
        fields = ("email", "first_name", "last_name", "phone")
        widgets: dict = {}
        labels: dict = {}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["birth_date"].widget.attrs["max"] = timezone.localdate().isoformat()

    def clean_email(self) -> str:
        email = (self.cleaned_data.get("email") or "").strip().lower()
        if not email:
            raise forms.ValidationError("Укажите email.")
        if User.objects.filter(email__iexact=email).exists():
            raise forms.ValidationError(DUPLICATE_EMAIL_MESSAGE)
        return email

    def clean_country(self) -> str:
        """Нормализовать выбранную страну к ISO alpha-2 (по умолчанию РФ)."""
        return normalize_country_code(
            self.cleaned_data.get("country"),
            default=DEFAULT_COUNTRY_CODE,
        )

    def clean_city(self) -> str:
        city = (self.cleaned_data.get("city") or "").strip()
        if not city:
            raise forms.ValidationError("Укажите населённый пункт.")
        from apps.core.localities import several_catalog_cities_message

        message = several_catalog_cities_message(city)
        if message:
            raise forms.ValidationError(message)
        return city

    def clean_birth_date(self) -> date:
        """Отклонить регистрацию игроков младше 14 лет."""
        birth_date = self.cleaned_data.get("birth_date")
        error = registration_age_error(birth_date)
        if error:
            raise forms.ValidationError(error)
        return cast(date, birth_date)

    def clean_phone(self) -> str:
        phone_raw = (self.cleaned_data.get("phone") or "").strip()
        if not phone_raw:
            raise forms.ValidationError("Укажите телефон.")

        raw_country = self.cleaned_data.get("country") or self.data.get(
            self.add_prefix("country")
        )
        default_region = normalize_country_code(
            str(raw_country) if raw_country else None,
            default=DEFAULT_COUNTRY_CODE,
        )
        normalized = normalize_phone(phone_raw, default_region=default_region)
        if not normalized:
            raise forms.ValidationError(
                "Введите корректный номер телефона: выберите страну и укажите "
                "номер полностью. Например: +7 999 123-45-67."
            )

        if User.objects.filter(phone=normalized).exists():
            raise forms.ValidationError(
                "Пользователь с таким телефоном уже зарегистрирован. "
                "Войдите в аккаунт или воспользуйтесь восстановлением пароля."
            )

        return normalized

    def clean_ntrp_level(self) -> Decimal:
        """Принять уровень силы с точкой или запятой и округлить до сотых."""
        val = self.cleaned_data.get("ntrp_level")
        if val in (None, ""):
            raise forms.ValidationError(
                "Укажите уровень силы от 1.50 до 7.00 (например 3.75) "
                "или пройдите калькулятор ниже."
            )
        level = Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if level < NTRP_MIN or level > NTRP_MAX:
            raise forms.ValidationError(
                "Уровень силы должен быть от 1.50 до 7.00. Например, 3.75."
            )
        return level

    def clean_password(self) -> str:
        """Проверить пароль стандартными валидаторами Django."""
        password = self.cleaned_data.get("password") or ""
        if not password:
            return password
        candidate = User(
            email=self.cleaned_data.get("email", ""),
            first_name=self.cleaned_data.get("first_name", ""),
            last_name=self.cleaned_data.get("last_name", ""),
        )
        try:
            validate_password(password, user=candidate)
        except ValidationError as exc:
            raise forms.ValidationError(exc.messages) from exc
        return password

    def clean_password_confirm(self) -> str:
        password = self.cleaned_data.get("password")
        password_confirm = self.cleaned_data.get("password_confirm") or ""
        if password and password_confirm and password != password_confirm:
            raise forms.ValidationError("Пароли не совпадают")
        return password_confirm

    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_password(self.cleaned_data["password"])
        user.first_name = self.cleaned_data.get("first_name", "").strip()
        user.last_name = self.cleaned_data.get("last_name", "").strip()
        user.phone = self.cleaned_data.get("phone", "").strip()
        user.email_verified = False
        if commit:
            user.save()
        return user


class PlayerProfileForm(forms.ModelForm):
    """Player profile edit form."""

    email = forms.EmailField(
        label="Email",
        required=False,
        widget=forms.EmailInput(attrs={"class": "form-control"}),
    )
    current_password = forms.CharField(
        label="Текущий пароль",
        required=False,
        strip=False,
        widget=forms.PasswordInput(
            attrs={"class": "form-control", "autocomplete": "current-password"}
        ),
        help_text="Нужен только при смене email.",
    )
    ntrp_level = NtrpDecimalField(
        label="Уровень силы (NTRP)",
        required=False,
        widget=forms.NumberInput(
            attrs={
                "class": "form-control",
                "min": "1.50",
                "max": "7.00",
                "step": "0.01",
            }
        ),
        help_text="Можно указать только один раз. Затем рейтинг меняется по результатам матчей.",
    )

    def clean_email(self) -> str:
        """Проверить новый адрес, сохранив текущий при отсутствии изменения."""
        email = (
            (self.cleaned_data.get("email") or getattr(self.user, "email", "") or "")
            .strip()
            .lower()
        )
        current = str(getattr(self.user, "email", "") or "")
        if email == current.strip().lower():
            return current
        if (
            email
            and User.objects.filter(email__iexact=email)
            .exclude(pk=self.user.pk if self.user else None)
            .exists()
        ):
            raise forms.ValidationError(DUPLICATE_EMAIL_MESSAGE)
        return str(email)

    def clean_ntrp_level(self) -> Decimal | None:
        """Проверить первый уровень, разрешив пока оставить его пустым."""
        value = self.cleaned_data.get("ntrp_level")
        if value is None:
            return None
        level = Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if not NTRP_MIN <= level <= NTRP_MAX:
            raise forms.ValidationError("Уровень силы должен быть от 1.50 до 7.00.")
        return level

    first_name = forms.CharField(
        label="Имя",
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    last_name = forms.CharField(
        label="Фамилия",
        widget=forms.TextInput(attrs={"class": "form-control"}),
    )
    phone = forms.CharField(
        label="Телефон",
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control js-phone-input",
                "placeholder": "Номер телефона",
                "autocomplete": "tel",
            }
        ),
        help_text="Выберите страну и укажите номер телефона.",
    )

    class Meta:
        model = Player
        fields = (
            "avatar",
            "birth_date",
            "gender",
            "forehand",
            "country",
            "city",
            "bio",
            "telegram",
            "whatsapp",
            "max_contact",
        )
        widgets = {
            "birth_date": forms.DateInput(
                attrs={"class": "form-control", "type": "date"},
                format="%Y-%m-%d",
            ),
            "gender": forms.Select(attrs={"class": "form-control"}),
            "forehand": forms.Select(attrs={"class": "form-control"}),
            "country": forms.Select(
                attrs={
                    "class": "form-control js-country-select",
                    "data-sync-phone-if-empty": "#id_phone",
                }
            ),
            "city": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Один населённый пункт, например Раменское",
                }
            ),
            "bio": forms.Textarea(attrs={"class": "form-control", "rows": 4}),
            "telegram": forms.TextInput(attrs={"class": "form-control"}),
            "whatsapp": forms.TextInput(attrs={"class": "form-control"}),
            "max_contact": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Ссылка на профиль MAX или номер телефона",
                }
            ),
        }
        labels = {
            "birth_date": "Дата рождения",
            "gender": "Пол",
            "forehand": "Ведущая рука",
            "country": "Страна",
            "city": "Населённый пункт",
            "bio": "О себе",
            "telegram": "Telegram",
            "whatsapp": "WhatsApp",
            "max_contact": "MAX",
        }

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user
        from .onboarding import tennis_strength_set

        if tennis_strength_set(self.instance):
            self.fields.pop("ntrp_level")
        if user:
            self.fields["email"].initial = user.email
            self.fields["first_name"].initial = user.first_name
            self.fields["last_name"].initial = user.last_name
            self.fields["phone"].initial = user.phone
        if not (user and user.email and user.has_usable_password()):
            self.fields.pop("current_password")
        self.fields["birth_date"].input_formats = ["%Y-%m-%d"]
        country_field = self.fields.get("country")
        if country_field is not None:
            country_field.required = False
            country_field.choices = list(COUNTRY_CHOICES)
            if not getattr(self.instance, "country", None):
                country_field.initial = DEFAULT_COUNTRY_CODE
        for fn in ("gender", "forehand"):
            f = self.fields.get(fn)
            if f and hasattr(f, "choices") and f.choices:
                choices = list(f.choices)
                if choices and choices[0][0] != "":
                    f.choices = [("", "———")] + choices

    def _check_email_change(self, cleaned_data: dict[str, Any]) -> None:
        """Разрешить смену адреса входа только подтверждённому владельцу."""
        from .reauth import confirm_account_owner, email_change_allowed

        new_email = cleaned_data.get("email")
        if not new_email or not self.user.email or new_email == self.user.email:
            return
        if not email_change_allowed(self.user):
            self.add_error("email", "Email меняли слишком часто. Попробуйте через час.")
            return
        error = confirm_account_owner(
            self.user, cleaned_data.get("current_password") or ""
        )
        if error:
            has_password_field = "current_password" in self.fields
            self.add_error("current_password" if has_password_field else "email", error)

    def clean(self):
        from django.core.exceptions import ValidationError

        cleaned_data = super().clean()
        if not self.user:
            return cleaned_data
        self._check_email_change(cleaned_data)
        city = (cleaned_data.get("city") or "").strip()
        if not city:
            return cleaned_data
        from apps.core.localities import several_catalog_cities_message

        message = several_catalog_cities_message(city)
        if message:
            self.add_error("city", message)
            return cleaned_data
        from apps.subscriptions.utils import normalize_city_for_pricing

        new_city_norm = normalize_city_for_pricing(city)
        if new_city_norm != "moscow":
            return cleaned_data
        try:
            sub = self.user.subscription
        except Exception:
            return cleaned_data
        if getattr(sub.tier, "is_free_tier", False):
            return cleaned_data
        if (
            not sub.is_valid()
            or not sub.purchase_city
            or normalize_city_for_pricing(sub.purchase_city) == "moscow"
        ):
            return cleaned_data
        raise ValidationError(
            "Нельзя сменить населённый пункт на Москву: у вас активна подписка по региональному тарифу. "
            "Дождитесь окончания подписки или отмените её в профиле, после этого можно будет сменить населённый пункт."
        )

    def clean_country(self) -> str:
        """Сохранить валидный код страны, по умолчанию использовав текущий или РФ."""
        fallback = getattr(self.instance, "country", None) or DEFAULT_COUNTRY_CODE
        return normalize_country_code(
            self.cleaned_data.get("country"),
            default=normalize_country_code(fallback, default=DEFAULT_COUNTRY_CODE),
        )

    def clean_avatar(self):
        """Корректно обработать очистку аватара через чекбокс ClearableFileInput."""
        if self.data.get("avatar-clear"):
            return False
        return self.cleaned_data.get("avatar")

    def clean_phone(self) -> str:
        """Нормализовать телефон любого государства к формату E.164."""
        raw = (self.cleaned_data.get("phone") or "").strip()
        if not raw:
            return ""
        raw_country = (
            self.cleaned_data.get("country")
            or self.data.get(self.add_prefix("country"))
            or getattr(self.instance, "country", None)
        )
        default_region = normalize_country_code(
            str(raw_country) if raw_country else None,
            default=DEFAULT_COUNTRY_CODE,
        )
        normalized = normalize_phone(raw, default_region=default_region)
        if normalized:
            return normalized
        original = str(getattr(self.user, "phone", "") or "").strip()
        if raw == original:
            return raw
        raise forms.ValidationError(
            "Введите корректный номер телефона: выберите страну и укажите "
            "номер полностью."
        )

    def clean_max_contact(self) -> str:
        """Нормализует контакт MAX как ссылку или номер телефона."""
        return normalize_max_contact(self.cleaned_data.get("max_contact"))

    def save(self, commit=True):
        """Сохранить профиль игрока и отправить security-уведомление при смене телефона.

        Args:
            commit (bool): Нужно ли сохранять изменения в БД немедленно.

        Returns:
            Player: Сохранённый профиль игрока.
        """
        player = super().save(commit=False)
        # Явно обрабатываем очистку аватара из ClearableFileInput,
        # чтобы удаление стабильно работало на любом backend хранилища.
        avatar_cleared = bool(self.cleaned_data.get("avatar") is False)
        if avatar_cleared and player.avatar:
            player.avatar.delete(save=False)
            player.avatar = None
        if self.user:
            old_email = self.user.email
            new_email = self.cleaned_data.get("email") or None
            email_changed = new_email != old_email
            self.user.email = new_email
            if email_changed:
                self.user.email_verified = False
            old_phone = str(getattr(self.user, "phone", "") or "").strip()
            self.user.first_name = self.cleaned_data["first_name"]
            self.user.last_name = self.cleaned_data["last_name"]
            self.user.phone = self.cleaned_data["phone"]
            if commit:
                # Остальные поля не трогаем: их могли изменить блокировка или
                # сброс пароля, пока форма была открыта.
                self.user.save(
                    update_fields=[
                        "first_name",
                        "last_name",
                        "phone",
                        "email",
                        "email_verified",
                    ]
                )
                if email_changed and new_email:
                    from django.db import transaction

                    from apps.core.email_service import (
                        send_email_verification,
                        send_login_method_changed_email,
                    )

                    from .models import EmailVerificationToken
                    from .reauth import count_email_change

                    count_email_change(self.user)
                    if old_email:
                        transaction.on_commit(
                            lambda: send_login_method_changed_email(
                                self.user,
                                old_email,
                                "Email для входа в аккаунт изменён на другой адрес.",
                            )
                        )
                    EmailVerificationToken.objects.filter(
                        user=self.user, used_at__isnull=True
                    ).update(used_at=timezone.now())
                    transaction.on_commit(lambda: send_email_verification(self.user))
                new_phone = str(self.user.phone or "").strip()
                if old_phone != new_phone:
                    try:
                        from apps.core.email_service import send_phone_changed_email

                        send_phone_changed_email(self.user, old_phone, new_phone)
                    except Exception:
                        logger.exception(
                            "send_phone_changed_email failed | user=%s",
                            self.user.pk,
                        )
        if commit:
            player.save()
        return player
