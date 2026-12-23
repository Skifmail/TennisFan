"""Проверки отправки main в GitVerse и запуска деплоя после неё."""

import json
import os
import subprocess
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Final

import pytest
import yaml

ROOT: Final = Path(__file__).resolve().parents[3]
WORKFLOW: Final = ROOT / ".github/workflows/mirror-gitverse.yml"
MIRROR_STEP: Final = "Push main to GitVerse"
DEPLOY_STEP: Final = "Start Dokploy deployment"
WEBHOOK_PATH: Final = "/api/deploy/compose/test-token"
COMMIT_MESSAGE: Final = 'feat: "кавычки" и $(id)\n\nвторая строка'


@dataclass
class FakeDokploy:
    """Принятые запросы и ответ, который отдаёт тестовый сервер."""

    url: str = ""
    status: int = 200
    requests: list[dict[str, Any]] = field(default_factory=list)


@pytest.fixture
def dokploy() -> Iterator[FakeDokploy]:
    """Поднимает локальный сервер вместо Dokploy.

    Yields:
        Состояние сервера: адрес, код ответа и полученные запросы.
    """
    state = FakeDokploy()

    class Handler(BaseHTTPRequestHandler):
        """Запоминает запрос и отвечает заданным кодом."""

        def do_POST(self) -> None:
            """Принимает запрос на деплой."""
            body = self.rfile.read(int(self.headers["Content-Length"]))
            state.requests.append(
                {
                    "path": self.path,
                    "event": self.headers["X-GitHub-Event"],
                    "body": json.loads(body),
                }
            )
            self.send_response(state.status)
            self.end_headers()
            self.wfile.write(b'{"message":"Branch Not Match"}')

        def log_message(self, *args: object) -> None:
            """Не засоряет вывод тестов."""

    server = HTTPServer(("127.0.0.1", 0), Handler)
    state.url = f"http://127.0.0.1:{server.server_port}{WEBHOOK_PATH}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield state
    server.shutdown()
    server.server_close()


@pytest.fixture
def repository(tmp_path: Path) -> Path:
    """Создаёт репозиторий с одним коммитом.

    Args:
        tmp_path: Временная папка теста.

    Returns:
        Путь к репозиторию.
    """
    path = tmp_path / "repo"
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.com"]
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(
        ["git", *identity, "commit", "-q", "--allow-empty", "-m", COMMIT_MESSAGE],
        cwd=path,
        check=True,
    )
    return path


def _steps() -> list[dict[str, Any]]:
    """Читает шаги задания mirror.

    Returns:
        Шаги в порядке выполнения.
    """
    workflow = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    steps: list[dict[str, Any]] = workflow["jobs"]["mirror"]["steps"]
    return steps


def _run_deploy(repository: Path, url: str) -> subprocess.CompletedProcess[str]:
    """Выполняет шаг запуска деплоя так же, как GitHub Actions.

    Args:
        repository: Репозиторий, из которого идёт деплой.
        url: Значение секрета DOKPLOY_WEBHOOK_URL.

    Returns:
        Код завершения и вывод шага.
    """
    script = next(step["run"] for step in _steps() if step.get("name") == DEPLOY_STEP)
    return subprocess.run(
        ["bash", "-e", "-c", script],
        cwd=repository,
        env={
            "PATH": os.environ["PATH"],
            "RUNNER_TEMP": str(repository.parent),
            "DOKPLOY_WEBHOOK_URL": url,
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_mirror_when_main_is_pushed_should_deploy_only_after_gitverse() -> None:
    """Деплой идёт после отправки кода и не запускается, если она не удалась."""
    names = [step.get("name") for step in _steps()]
    assert names.index(MIRROR_STEP) < names.index(DEPLOY_STEP)
    assert all(
        "if" not in step and not step.get("continue-on-error") for step in _steps()
    )


@pytest.mark.parametrize("suffix", ["", "\n", " "])
def test_deploy_when_webhook_accepts_should_send_main_commit(
    dokploy: FakeDokploy, repository: Path, suffix: str
) -> None:
    """Dokploy получает ветку, номер и текст коммита, даже если в секрете пробел."""
    result = _run_deploy(repository, dokploy.url + suffix)

    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=repository, text=True
    ).strip()
    assert result.returncode == 0, result.stdout + result.stderr
    assert dokploy.requests == [
        {
            "path": WEBHOOK_PATH,
            "event": "push",
            "body": {
                "ref": "refs/heads/main",
                "head_commit": {"id": head, "message": COMMIT_MESSAGE},
                "commits": [],
            },
        }
    ]


@pytest.mark.parametrize("status", [301, 400, 404])
def test_deploy_when_dokploy_refuses_should_fail_with_reason(
    dokploy: FakeDokploy, repository: Path, status: int
) -> None:
    """Отказ Dokploy, в том числе с кодом 301, не выдаётся за успех."""
    dokploy.status = status

    result = _run_deploy(repository, dokploy.url)

    assert result.returncode == 1
    assert f"код {status}" in result.stdout
    assert "Branch Not Match" in result.stdout
    assert "test-token" not in result.stdout + result.stderr


@pytest.mark.parametrize("url", ["", "http://127.0.0.1:3000/dashboard/project/1"])
def test_deploy_when_secret_is_wrong_should_explain_what_to_add(
    repository: Path, url: str
) -> None:
    """Без верного секрета шаг падает и называет его имя."""
    result = _run_deploy(repository, url)

    assert result.returncode == 1
    assert "DOKPLOY_WEBHOOK_URL" in result.stdout
