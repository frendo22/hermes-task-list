"""``hermes task-list recheck enable|disable|status``: the optional scheduled recheck job.

``enable`` saves any given flags to the plugin settings, writes a small gate launcher to
``<HERMES_HOME>/scripts/task_list_recheck_gate.py`` (cron only runs scripts from that folder), and
(re)creates the cron job ``task-list-recheck`` with ``hermes cron create`` from the settings: schedule,
model, provider, delivery target, the gate script and the ``task-list:recheck`` skill. Run it again
after changing the schedule, model, provider or delivery target. The sources, areas and the card limit
are read by the gate on every run, so they apply at once. ``disable`` removes the job and the launcher.
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
from pathlib import Path
from typing import Any, Callable, Optional

from .settings import load_settings

JOB_NAME: str = "task-list-recheck"
GATE_FILENAME: str = "task_list_recheck_gate.py"
SKILL_NAME: str = "task-list:recheck"
PROMPT: str = (
    "Recheck the open Task List cards listed in the script output above. Follow the task-list:recheck "
    "skill: check each card's links with the tools you have, then close or update it with the task_list "
    "tool, or leave it. Reply [SILENT] if nothing changed."
)
FLAG_SETTINGS: dict[str, str] = {
    "schedule": "recheck_schedule",
    "model": "recheck_model",
    "provider": "recheck_provider",
    "deliver": "recheck_deliver",
}

GATE_LAUNCHER: str = '''"""Task List recheck gate launcher, written by `hermes task-list recheck enable`.

Loads the installed task-list plugin from the folder below and runs its recheck gate, which prints
one JSON line for cron. Delete it with `hermes task-list recheck disable`.
"""
import importlib
import importlib.util
import sys

PLUGIN_DIR = {plugin_dir!r}
NAME = "hermes_task_list_plugin"
spec = importlib.util.spec_from_file_location(NAME, PLUGIN_DIR + "/__init__.py", submodule_search_locations=[PLUGIN_DIR])
module = importlib.util.module_from_spec(spec)
sys.modules[NAME] = module
spec.loader.exec_module(module)
sys.exit(importlib.import_module(NAME + ".recheck_gate").main())
'''


def _hermes_home() -> Path:
    from hermes_constants import get_hermes_home

    return get_hermes_home()


def _hermes_argv() -> list[str]:
    """``hermes -p <profile>`` for the profile this command runs in. The profile is always named
    (``default`` too), so the child never falls back to a different sticky profile."""
    from hermes_constants import profile_name_for_home

    executable: Optional[str] = shutil.which("hermes")
    if executable is None:
        raise RuntimeError("the hermes command is not on PATH")
    profile: Optional[str] = profile_name_for_home(_hermes_home())
    if not profile:
        raise RuntimeError(f"{_hermes_home()} is not a Hermes profile home; run this with `hermes -p <profile>`")
    return [executable, "-p", profile]


def _run(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)


def job_exists(run: Callable[[list[str]], subprocess.CompletedProcess[str]] = _run) -> bool:
    done = run(_hermes_argv() + ["cron", "list", "--all"])
    if done.returncode != 0:
        raise RuntimeError(f"hermes cron list failed: {(done.stderr or done.stdout).strip()[:300]}")
    return any(line.split(":", 1)[-1].strip() == JOB_NAME
               for line in done.stdout.splitlines() if line.strip().startswith("Name:"))


def create_args(settings: dict[str, Any]) -> list[str]:
    """``hermes cron create`` arguments (after ``hermes [-p profile]``) for the current settings."""
    args: list[str] = ["cron", "create", settings["recheck_schedule"], PROMPT, "--name", JOB_NAME,
                       "--script", GATE_FILENAME, "--skill", SKILL_NAME, "--deliver", settings["recheck_deliver"] or "local"]
    if settings["recheck_model"]:
        args += ["--model", settings["recheck_model"]]
    if settings["recheck_provider"]:
        args += ["--provider", settings["recheck_provider"]]
    return args


def write_launcher(plugin_dir: Path) -> Path:
    scripts: Path = _hermes_home() / "scripts"
    scripts.mkdir(parents=True, exist_ok=True)
    target: Path = scripts / GATE_FILENAME
    target.write_text(GATE_LAUNCHER.format(plugin_dir=str(plugin_dir)), encoding="utf-8")
    return target


def setup_parser(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="task_list_command", required=True)
    recheck = sub.add_parser("recheck", help="Scheduled recheck of open cards (cron job task-list-recheck)")
    actions = recheck.add_subparsers(dest="recheck_action", required=True)
    enable = actions.add_parser("enable", help="Create or re-create the recheck job from the settings")
    enable.add_argument("--schedule", help="Cron expression or interval, for example 'every 6h' or '0 9 * * 1-5'")
    enable.add_argument("--model", help="Model for the recheck run (default: the profile's model)")
    enable.add_argument("--provider", help="Provider for that model")
    enable.add_argument("--deliver", help="Where the run's reply goes: local, origin, bot-chat, telegram, ...")
    actions.add_parser("disable", help="Remove the recheck job")
    actions.add_parser("status", help="Show the recheck settings and whether the job exists")


def make_handler(set_config: Callable[[str, Any], None], plugin_dir: Path,
                 run: Callable[[list[str]], subprocess.CompletedProcess[str]] = _run) -> Callable[[argparse.Namespace], int]:
    def handle(args: argparse.Namespace) -> int:
        try:
            if args.recheck_action == "enable":
                return _enable(args, set_config, plugin_dir, run)
            if args.recheck_action == "disable":
                return _disable(set_config, run)
            return _status(run)
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            print(f"task-list recheck: {exc}")
            return 1

    return handle


def _enable(args: argparse.Namespace, set_config: Callable[[str, Any], None], plugin_dir: Path,
            run: Callable[[list[str]], subprocess.CompletedProcess[str]]) -> int:
    for flag, key in FLAG_SETTINGS.items():
        value: Optional[str] = getattr(args, flag, None)
        if value is not None:
            set_config(key, value.strip())
    settings: dict[str, Any] = load_settings()
    write_launcher(plugin_dir)
    if job_exists(run):
        removed = run(_hermes_argv() + ["cron", "remove", JOB_NAME])
        if removed.returncode != 0:
            raise RuntimeError(f"could not remove the old job: {(removed.stderr or removed.stdout).strip()[:300]}")
    created = run(_hermes_argv() + create_args(settings))
    if created.returncode != 0:
        raise RuntimeError(f"hermes cron create failed: {(created.stderr or created.stdout).strip()[:500]}")
    set_config("recheck_enabled", True)
    print(f"Recheck job {JOB_NAME} created: schedule {settings['recheck_schedule']!r}, "
          f"model {settings['recheck_model'] or '(profile default)'}, deliver {settings['recheck_deliver'] or 'local'}, "
          f"up to {settings['recheck_max_cards']} cards per run.")
    return 0


def _disable(set_config: Callable[[str, Any], None], run: Callable[[list[str]], subprocess.CompletedProcess[str]]) -> int:
    set_config("recheck_enabled", False)
    if job_exists(run):
        removed = run(_hermes_argv() + ["cron", "remove", JOB_NAME])
        if removed.returncode != 0:
            raise RuntimeError(f"could not remove the job: {(removed.stderr or removed.stdout).strip()[:300]}")
        print(f"Recheck job {JOB_NAME} removed.")
    else:
        print(f"No job named {JOB_NAME}; rechecks are off.")
    launcher: Path = _hermes_home() / "scripts" / GATE_FILENAME
    if launcher.is_file():
        launcher.unlink()
    return 0


def _status(run: Callable[[list[str]], subprocess.CompletedProcess[str]]) -> int:
    settings: dict[str, Any] = load_settings()
    exists: bool = job_exists(run)
    enabled_text: str = "off"
    if settings["recheck_enabled"]:
        enabled_text = "on"
    job_text: str = "not created"
    if exists:
        job_text = "present"
    provider_text: str = ""
    if settings["recheck_provider"]:
        provider_text = f" ({settings['recheck_provider']})"
    print(f"Rechecks: {enabled_text} in settings; "
          f"cron job {JOB_NAME}: {job_text}")
    print(f"  schedule: {settings['recheck_schedule']}")
    print(f"  model: {settings['recheck_model'] or '(profile default)'}"
          + provider_text)
    print(f"  deliver: {settings['recheck_deliver'] or 'local'}")
    print(f"  sources: {', '.join(settings['recheck_sources']) or '(none)'}")
    print(f"  areas: {', '.join(settings['recheck_areas']) or '(all)'}")
    print(f"  max cards per run: {settings['recheck_max_cards']}")
    if settings["recheck_enabled"] and not exists:
        print("Run `hermes task-list recheck enable` to create the job.")
    return 0
