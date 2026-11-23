#!/usr/bin/env python3
#
# Copyright 2026 ITCase (info@itcase.pro)

import argparse
import io
import logging
import os
import signal
import smtplib
import time
from configparser import ConfigParser, SectionProxy
from email.message import EmailMessage
from pathlib import Path

import invoke  # pip install invoke

FILE = Path(__file__)
BASE_DIR = FILE.parent


# ****************************************************************
# GIT


GITHUB_ERRORS_SKIP = (
    # git
    "closed by remote host",
    "Connection reset",
    "Could not read from remote repository",
    # docker
    "Error response from daemon",
    "failed to do request",
    "net/http",
)


def _git_get_branch(context: invoke.context.Context, remote: str):
    branch = context.run("git rev-parse --abbrev-ref HEAD").stdout.strip()
    res = context.run(f"git fetch -q {remote} {branch}", warn=True)
    if res.exited != 0:
        if any(error in res.stderr for error in GITHUB_ERRORS_SKIP):
            _log(f"Проблемы с сетью: {res.stderr}", "error")
            return
        raise invoke.exceptions.UnexpectedExit(res)
    # Only commits on remote that are missing locally
    updates_count = int(context.run(f"git rev-list --count HEAD..{remote}/{branch}").stdout.strip())
    if updates_count < 1:
        _log("Нет изменений в GIT-репозитории")
        return
    return branch


# ****************************************************************
# LOG


LOGGER = logging.getLogger(FILE.stem)


def _configure_logger(log_file, log_debug, mode="w"):
    handler = logging.FileHandler(log_file, mode)
    handler.setFormatter(logging.Formatter("%(asctime)s    %(levelname)s    %(message)s"))
    LOGGER.addHandler(handler)
    LOGGER.setLevel(logging.DEBUG if log_debug else logging.INFO)


def _log(message: str, method="info"):
    getattr(LOGGER, method)(message)


# ****************************************************************
# DJANGO


def deploy_django(context: invoke.context.Context, config: SectionProxy):
    _log("Django-код: обновляем...")
    git_branch = None
    with context.cd(config["PATH"]):
        git_remote = config.get("GIT_REMOTE", "origin")
        git_branch = _git_get_branch(context, git_remote)
        if git_branch is None:
            return
        _log("Получаем изменения")
        context.run(f"git pull {git_remote} {git_branch}")

        venv_activate = config["VENV_ACTIVATE"]
        with context.prefix(f"source {venv_activate}"):
            poetry = config["POETRY"]
            _log("Устанавливаем зависимости")
            context.run(f"{poetry} install --no-root --without=dev,itcase,test")
            _log("Накатываем миграции на БД")
            context.run("python manage.py migrate --noinput")
            _log("Копируем статику")
            context.run("python manage.py collectstatic --noinput")

        _log("Перезагружаем uWSGI")
        Path(config["UWSGI_TOUCH"]).touch()

    _log("Django-код: готово!")
    return True


# ****************************************************************
# NEXTJS


def _docker_image_id(context: invoke.context.Context, docker_image: str) -> str:
    res = context.run(
        "docker inspect --format='{{.Id}}' %s" % docker_image,
        warn=True,
    )
    if res.exited != 0:
        return ""
    return res.stdout.strip()


def deploy_nextjs(context: invoke.context.Context, config: SectionProxy):
    _log("NextJS-код: обновляем...")

    _log(f"Авторизуемся в {config['GHCR_SERVER']}")
    res = context.run(
        f"docker login {config['GHCR_SERVER']} --username {config['GHCR_USERNAME']} --password-stdin",
        in_stream=io.StringIO(f"{config['GHCR_TOKEN']}\n"),
        warn=True,
    )
    if res.exited != 0:
        if any(error in res.stderr for error in GITHUB_ERRORS_SKIP):
            _log(f"Проблемы с сетью: {res.stderr}", "error")
            return
        raise invoke.exceptions.UnexpectedExit(res)

    docker_image = (
        f"{config['GHCR_SERVER']}/{config['GHCR_NAMESPACE']}/{config['GHCR_IMAGE_NAME']}:{config['GHCR_IMAGE_TAG']}"
    ).lower()

    old_image_id = _docker_image_id(context, docker_image)

    _log(f"Получаем Docker-образ {docker_image}")
    res = context.run(f"docker image pull {docker_image}", warn=True)
    if res.exited != 0:
        if "manifest unknown" in res.stderr:
            _log(f"Нет обновлений Docker-образа {docker_image}")
            return
        if any(error in res.stderr for error in GITHUB_ERRORS_SKIP):
            _log(f"Проблемы с сетью: {res.stderr}", "error")
            return
        raise invoke.exceptions.UnexpectedExit(res)

    new_image_id = _docker_image_id(context, docker_image)
    if old_image_id and new_image_id and old_image_id == new_image_id:
        _log(f"Нет обновлений Docker-образа {docker_image}")
        return

    _log(f"Останавливаем старый Docker-контейнер {config['DOCKER_CONTAINER_NAME']}")
    context.run(f"docker rm --force {config['DOCKER_CONTAINER_NAME']}")

    _log(
        f"Запускаем обновлённый Docker-контейнер {config['DOCKER_CONTAINER_NAME']}"
        f" на порту {config['DOCKER_CONTAINER_HOST_PORT']}"
    )
    context.run(
        f"docker run -d -p 127.0.0.1:{config['DOCKER_CONTAINER_HOST_PORT']}:3000"
        f" --name={config['DOCKER_CONTAINER_NAME']} --restart=always --quiet {docker_image}"
    )

    _log("Удаляем ненужные Docker-образы")
    context.run("docker image prune --force", warn=True)

    _log("NextJS-код: готово!")
    return True


# ****************************************************************
# STORYBOOK


def deploy_storybook(context: invoke.context.Context, config: SectionProxy):
    _log("StoryBook: собираем...")
    git_branch = None
    with context.cd(config["PATH"]):
        git_remote = config.get("GIT_REMOTE", "origin")
        git_branch = _git_get_branch(context, git_remote)
        if git_branch is None:
            return
        _log("Чистим локальные изменения")
        context.run("git reset --hard && git clean -fd")
        _log("Получаем изменения")
        context.run(f"git pull {git_remote} {git_branch}")
        _log("Устанавливаем зависимости")
        context.run("npm install --force")
        _log("Чистим файловый кэш NodeJS")
        context.run("rm -rf node_modules/.cache")
        _log("Собираем обновлённый код")
        context.run(f"npx --yes storybook build --output-dir {config['OUTPUT']}")
    _log("StoryBook: готово!")
    return True


# ****************************************************************
# MAIN


def _get_config(path: str):
    _path = Path(path)
    config = ConfigParser()
    config.read(_path)
    _log(f"Используем конфиг: {_path.absolute()}")
    return config


def _send_email(config: SectionProxy, subject: str, body: str):
    _log("Подключаемся к SMTP-серверу", "debug")
    server = smtplib.SMTP(config["HOST"], int(config["PORT"]))
    try:
        if config.getboolean("USE_TLS", fallback=False):
            _log("Устанавливаем TLS-соединение", "debug")
            server.ehlo()
            server.starttls()

        _log("Авторизуемся", "debug")
        server.login(config["USER"], config["PASSWORD"])

        _log("Создаём сообщение", "debug")
        msg = EmailMessage()
        msg.set_content(body)
        msg["From"] = config["USER"]
        msg["Subject"] = subject

        for recipient in str(config["RECIPIENTS"]).split(","):
            recipient = recipient.strip()
            _log(f'Отправка сообщения на "{recipient}"')
            msg["To"] = recipient
            try:
                server.send_message(msg)
            except Exception as e:
                _log(str(e), "error")
            del msg["To"]
    finally:
        _log("Отключаемся от сервера", "debug")
        try:
            server.quit()
        except Exception:
            server.close()


def _send_email_fail(config: SectionProxy, body: str):
    return _send_email(config, f'Проблемы с деплоем проекта {config["PROJECT"]}', body)


def _send_email_success(config: SectionProxy, body: str):
    return _send_email(config, f'Успешный деплой проекта {config["PROJECT"]}', body)


class _TimeoutException(Exception):
    def __init__(self, timeout: int):
        super().__init__(f"Прибили по таймауту через {timeout} секунд")


LOCK_FILE = BASE_DIR / "lock"


def _try_acquire_lock() -> bool:
    """Atomically create lock file. Returns False if already locked."""
    try:
        fd = os.open(LOCK_FILE, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    os.close(fd)
    return True


def _read_child_pids(pid: int) -> list[int]:
    """Return direct child PIDs from /proc (Linux)."""
    children_path = Path(f"/proc/{pid}/task/{pid}/children")
    try:
        text = children_path.read_text()
    except (FileNotFoundError, PermissionError, ProcessLookupError):
        return []
    return [int(part) for part in text.split() if part]


def _collect_descendant_pids(pid: int) -> list[int]:
    """Depth-first list of all descendant PIDs (children before parents)."""
    result: list[int] = []
    for child in _read_child_pids(pid):
        result.extend(_collect_descendant_pids(child))
        result.append(child)
    return result


def _signal_pids(pids: list[int], sig: signal.Signals) -> None:
    for pid in pids:
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            pass


def _kill_child_processes(pid: int | None = None) -> None:
    """SIGTERM then SIGKILL the process tree under pid (default: current)."""
    root = os.getpid() if pid is None else pid
    descendants = _collect_descendant_pids(root)
    if not descendants:
        return
    _signal_pids(descendants, signal.SIGTERM)
    time.sleep(0.5)
    still_alive = [p for p in descendants if Path(f"/proc/{p}").exists()]
    _signal_pids(still_alive, signal.SIGKILL)


def main(args):
    def _timeout_handler(signum, frame):
        raise _TimeoutException(args.timeout)

    signal.signal(signal.SIGALRM, _timeout_handler)
    signal.alarm(args.timeout)

    log_file = Path(args.log)

    try:
        context = invoke.context.Context(invoke.config.Config(overrides={"run": {"hide": "both"}}))
        config = _get_config(args.config)
        result_django = deploy_django(context, config["DJANGO"])
        result_nextjs = deploy_nextjs(context, config["NEXTJS"])
        try:
            deploy_storybook(context, config["STORYBOOK"])
        except Exception as e:
            _log(str(e), "error")
    except Exception as err:
        _log(str(err), "error")
        try:
            _log("Отправка письма с ошибками", "debug")
            _send_email_fail(config["EMAIL"], log_file.read_text())
        except Exception as e:
            _log(str(e), "error")
        if isinstance(err, _TimeoutException):
            _kill_child_processes()
            LOCK_FILE.unlink(missing_ok=True)
        exit(1)
    else:
        LOCK_FILE.unlink(missing_ok=True)
    finally:
        signal.alarm(0)

    if result_django or result_nextjs:
        _log("Отправка письма об успешном деплое", "debug")
        try:
            _send_email_success(config["EMAIL"], log_file.read_text())
        except Exception as e:
            _log(str(e), "error")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()

    DEFAULT_CONFIG_FILE = (BASE_DIR / "config.ini").absolute()
    parser.add_argument(
        "-c", "--config", default=DEFAULT_CONFIG_FILE, help=f'Путь к конфигу. По-умолчанию: "{DEFAULT_CONFIG_FILE}"'
    )

    parser.add_argument("-d", "--debug", action="store_true")

    DEFAULT_LOG_FILE = (BASE_DIR / f"{FILE.stem}.log").absolute()
    parser.add_argument(
        "-l", "--log", default=DEFAULT_LOG_FILE, help=f'Путь к файлу лога. По-умолчанию: "{DEFAULT_LOG_FILE}"'
    )

    DEFAULT_TIMEOUT = 15 * 60  # секунды
    parser.add_argument(
        "-t",
        "--timeout",
        type=int,
        default=DEFAULT_TIMEOUT,
        help=f'Время выполнения скрипта. По-умолчанию: "{DEFAULT_TIMEOUT}"',
    )

    args = parser.parse_args()

    if not _try_acquire_lock():
        _configure_logger(args.log, args.debug, mode="a")
        _log("Процесс выполняется или завершился с ошибкой", "warning")
        exit(0)

    _configure_logger(args.log, args.debug, mode="w")
    main(args)
