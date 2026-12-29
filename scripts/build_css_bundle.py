"""Собирает единый CSS-бандл из `static/css/style.css` с инлайном `@import`."""

from __future__ import annotations

import re
from pathlib import Path

IMPORT_RE = re.compile(r"@import\s+url\(['\"](?P<path>[^'\"]+)['\"]\);\s*")
URL_RE = re.compile(r"url\((?P<quote>['\"]?)(?P<path>[^)\"']+)(?P=quote)\)")
PROTECTED_TOKEN_RE = re.compile(
    r"(\"(?:\\.|[^\"\\])*\"|\'(?:\\.|[^\'\\])*\'|url\([^)]*\))"
)


def _minify_css(css: str) -> str:
    """Безопасно минифицирует CSS без изменения строк, `url(...)` и `calc(...)`.

    Удаляет блочные комментарии вне кавычек и схлопывает лишние пробелы вокруг
    `{`, `}`, `;` и `,`, сохраняя пробелы перед `:` (для селекторов потомков с
    псевдоклассами) и вокруг операторов `+`/`-` внутри `calc(...)`.

    Args:
        css: Исходный CSS-текст бандла.

    Returns:
        str: Минифицированный CSS.
    """
    out: list[str] = []
    i = 0
    n = len(css)
    while i < n:
        ch = css[i]
        if ch in ('"', "'"):
            quote = ch
            j = i + 1
            while j < n:
                if css[j] == "\\":
                    j += 2
                    continue
                if css[j] == quote:
                    j += 1
                    break
                j += 1
            out.append(css[i:j])
            i = j
        elif ch == "/" and i + 1 < n and css[i + 1] == "*":
            end = css.find("*/", i + 2)
            i = n if end == -1 else end + 2
        else:
            out.append(ch)
            i += 1

    stripped = "".join(out)
    tokens = PROTECTED_TOKEN_RE.split(stripped)
    for idx in range(0, len(tokens), 2):
        chunk = re.sub(r"\s+", " ", tokens[idx])
        chunk = re.sub(r"\s*([{};,])\s*", r"\1", chunk)
        chunk = re.sub(r";\}", "}", chunk)
        tokens[idx] = chunk
    return "".join(tokens).strip()


def _rewrite_css_urls(content: str, imported_css_path: Path, output_path: Path) -> str:
    """Переписывает относительные `url(...)` под директорию итогового бандла.

    Args:
        content: Содержимое импортируемого CSS.
        imported_css_path: Файл, из которого пришёл CSS-контент.
        output_path: Путь к итоговому `style.min.css`.

    Returns:
        str: CSS-контент с обновлёнными относительными путями.
    """

    def _replace(match: re.Match[str]) -> str:
        raw_path = match.group("path").strip()
        quote = match.group("quote") or ""
        if raw_path.startswith(("http://", "https://", "data:", "/", "#")):
            return match.group(0)
        source_dir = imported_css_path.parent.resolve()
        output_dir = output_path.parent.resolve()
        target_path = (source_dir / raw_path).resolve()
        rewritten_path = Path(
            re.sub(r"\\", "/", str(target_path.relative_to(output_dir.parent)))
        )
        # Для файлов в static/fonts/... нужна ссылка ../fonts/... из static/css/style.min.css.
        if rewritten_path.parts and rewritten_path.parts[0] == "static":
            rewritten_path = Path(*rewritten_path.parts[1:])
        relative_from_output = Path("..") / rewritten_path
        return f"url({quote}{relative_from_output.as_posix()}{quote})"

    return URL_RE.sub(_replace, content)


def build_css_bundle(source_path: Path, output_path: Path) -> None:
    """Собирает CSS-файл с раскрытием локальных `@import`.

    Args:
        source_path: Путь к исходному CSS-файлу.
        output_path: Путь, куда будет сохранён собранный бандл.

    Returns:
        None: Файл записывается на диск.
    """
    source_dir = source_path.parent
    source_content = source_path.read_text(encoding="utf-8")
    parts: list[str] = []
    tail: list[str] = []
    for line in source_content.splitlines():
        match = IMPORT_RE.match(line)
        if not match:
            tail.append(line)
            continue
        import_path = match.group("path")
        if not import_path.startswith("./"):
            continue
        imported_css_path = source_dir / import_path.removeprefix("./")
        imported_content = imported_css_path.read_text(encoding="utf-8").rstrip()
        imported_content = _rewrite_css_urls(
            content=imported_content,
            imported_css_path=imported_css_path,
            output_path=output_path,
        )
        parts.append(imported_content)
    parts.append("\n".join(tail).rstrip())
    bundled = "\n\n".join(parts).strip()
    output_path.write_text(_minify_css(bundled) + "\n", encoding="utf-8")


def main() -> None:
    """Точка входа сборки CSS-бандла.

    Returns:
        None.
    """
    root = Path(__file__).resolve().parents[1]
    source = root / "static" / "css" / "style.css"
    output = root / "static" / "css" / "style.min.css"
    build_css_bundle(source_path=source, output_path=output)


if __name__ == "__main__":
    main()
