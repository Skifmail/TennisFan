"""Редактируемый «Балл» рейтинга в карточке игрока админки."""

from __future__ import annotations

from typing import Any, Final, cast

from django import forms

from apps.users.ranking import ranking_score

# Защита от опечатки: реальные баллы — сотни и тысячи.
MAX_SCORE: Final[int] = 1_000_000
SCORE_HELP: Final[str] = (
    "Впишите нужный балл, новые матчи прибавятся к нему как обычно. "
    "Чтобы убрать поправку, очистите поле."
)


class RankingScoreFormMixin(forms.ModelForm):
    """Показывает итоговый балл, а сохраняет только разницу с расчётом.

    Балл пересчитывается после каждого матча, поэтому введённое число нельзя
    хранить как есть: следующая победа его бы не изменила. Хранится поправка
    ``ranking_adjustment``, и новые матчи прибавляются к ней как обычно.
    """

    ranking_score = forms.IntegerField(
        label="Балл",
        required=False,
        min_value=-MAX_SCORE,
        max_value=MAX_SCORE,
        # Сравнение идёт с тем, что было на экране: пока форма открыта, матч
        # мог изменить балл, и это не должно считаться ручной правкой.
        show_hidden_initial=True,
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        """Подставить текущий балл и показать, из чего он складывается."""
        super().__init__(*args, **kwargs)
        by_matches = ranking_score(
            self.instance.matches_won, self.instance.matches_played
        )
        adjustment = self.instance.ranking_adjustment
        adjustment_label = f"{adjustment:+d}" if adjustment else "нет"
        field = self.fields["ranking_score"]
        if self.instance.pk:
            field.initial = by_matches + adjustment
        field.help_text = (
            f"По матчам: {by_matches}. Ручная поправка: {adjustment_label}. "
            + SCORE_HELP
        )

    def clean(self) -> dict[str, Any]:
        """Перевести введённый балл в поправку к расчёту по матчам."""
        cleaned_data = cast(dict[str, Any], super().clean())
        if "ranking_score" in self.changed_data and not self.errors:
            entered = cleaned_data.get("ranking_score")
            by_matches = ranking_score(
                cleaned_data.get("matches_won"), cleaned_data.get("matches_played")
            )
            self.instance.ranking_adjustment = (
                0 if entered is None else entered - by_matches
            )
        return cleaned_data
