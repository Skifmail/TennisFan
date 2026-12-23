"""Названия событий интерфейса для экрана аналитики.

Имя события задаётся в шаблоне атрибутом ``data-analytics`` или уже имеющейся
целью Метрики ``data-metrika-goal``. Каждое имя должно быть подписано здесь.
"""

from __future__ import annotations

from typing import Final

EVENT_LABELS: Final[dict[str, str]] = {
    "tournament_cta_click": "Участие в турнире",
    "tournament_fee_pay": "Оплата взноса за турнир",
    "training_enroll": "Запись на тренировку",
    "court_booking": "Бронирование корта",
    "sparring_create": "Создание заявки на спарринг",
    "sparring_respond": "Отклик на спарринг",
    "club_join": "Вступление в клуб",
    "subscription_buy": "Покупка подписки",
    "payment_submit": "Переход к оплате",
    "donation_submit": "Поддержка проекта",
    "shop_buy": "Покупка в магазине",
    "registration_submit": "Отправка формы регистрации",
}
