from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import TextIO

from .cli_output import (
    _mirror_selector_context_lines,
    _render_collection_list_text,
    _render_summary_entry,
    _write_success,
)
from .config import AppConfig
from .errors import UsageError
from .exit_codes import ExitCode
from .runtime import load_bootstrapped_config, open_operation_runtime
from .selectors import resolve_mirror_selector, snapshot_name_for_mirror
from .snapshot_publish import (
    cleanup_publication_revisions,
    drop_publication,
    list_publication_revisions,
    list_publications,
    publish_snapshot,
    rollback_publication,
    show_publication,
)


def register_publish_commands(subparsers: argparse._SubParsersAction) -> None:
    publish_parser = subparsers.add_parser("publish", help="filesystem publication workflows")
    publish_subparsers = publish_parser.add_subparsers(dest="publish_command")

    publish_list_parser = publish_subparsers.add_parser("list", help="list active publications")
    publish_list_parser.add_argument(
        "--for-mirror",
        dest="for_mirror",
        help="filter publications to those whose active snapshots come from a mirror selector",
    )
    publish_list_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    publish_list_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    publish_list_parser.add_argument(
        "--details",
        action="store_true",
        help="show full details for each publication in text output",
    )
    publish_list_parser.set_defaults(handler=_handle_publish_list)

    publish_show_parser = publish_subparsers.add_parser(
        "show",
        help="show one publication",
        usage="amp publish show [-h] name [--config CONFIG] [--format {text,json}]",
    )
    publish_show_parser.add_argument("name", help="publication name")
    publish_show_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    publish_show_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    publish_show_parser.set_defaults(handler=_handle_publish_show)

    publish_revisions_parser = publish_subparsers.add_parser(
        "revisions",
        help="list publication history entries and show which revisions remain rollback targets",
        usage="amp publish revisions [-h] name [--config CONFIG] [--format {text,json}]",
    )
    publish_revisions_parser.add_argument("name", help="publication name")
    publish_revisions_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    publish_revisions_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    publish_revisions_parser.set_defaults(handler=_handle_publish_revisions)

    publish_apply_parser = publish_subparsers.add_parser(
        "apply",
        help="publish a snapshot to a filesystem target",
        usage=(
            "amp publish apply [-h] name [snapshot] [--snapshot SNAPSHOTS] "
            "[--from-mirror FROM_MIRROR] [--snapshot-suffix SNAPSHOT_SUFFIX] "
            "[--progress] [--config CONFIG] [--format {text,json}]"
        ),
    )
    publish_apply_parser.add_argument("name", help="publication name")
    publish_apply_parser.add_argument("snapshot", nargs="?", help="snapshot name")
    publish_apply_parser.add_argument(
        "--snapshot",
        dest="snapshots",
        action="append",
        help="snapshot name to include in the publication (repeatable)",
    )
    publish_apply_parser.add_argument(
        "--from-mirror",
        dest="from_mirror",
        help="mirror or mirror-group selector to derive snapshot names from",
    )
    publish_apply_parser.add_argument(
        "--snapshot-suffix",
        help="suffix to append to each selected mirror name when deriving snapshot names",
    )
    publish_apply_parser.add_argument(
        "--progress",
        action="store_true",
        help="display publish progress on stderr while building the publication",
    )
    publish_apply_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    publish_apply_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    publish_apply_parser.set_defaults(handler=_handle_publish_apply)

    publish_switch_parser = publish_subparsers.add_parser(
        "switch",
        help="switch an existing publication to a new snapshot set in place",
        usage=(
            "amp publish switch [-h] name [snapshot] [--snapshot SNAPSHOTS] "
            "[--from-mirror FROM_MIRROR] [--snapshot-suffix SNAPSHOT_SUFFIX] "
            "[--progress] [--config CONFIG] [--format {text,json}]"
        ),
    )
    publish_switch_parser.add_argument("name", help="publication name")
    publish_switch_parser.add_argument("snapshot", nargs="?", help="snapshot name")
    publish_switch_parser.add_argument(
        "--snapshot",
        dest="snapshots",
        action="append",
        help="snapshot name to include in the publication (repeatable)",
    )
    publish_switch_parser.add_argument(
        "--from-mirror",
        dest="from_mirror",
        help="mirror or mirror-group selector to derive snapshot names from",
    )
    publish_switch_parser.add_argument(
        "--snapshot-suffix",
        help="suffix to append to each selected mirror name when deriving snapshot names",
    )
    publish_switch_parser.add_argument(
        "--progress",
        action="store_true",
        help="display publish progress on stderr while building the replacement publication",
    )
    publish_switch_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    publish_switch_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    publish_switch_parser.set_defaults(handler=_handle_publish_switch)

    publish_rollback_parser = publish_subparsers.add_parser(
        "rollback",
        help="rollback a publication to an earlier successful revision",
        usage=(
            "amp publish rollback [-h] name [--to-revision TO_REVISION] "
            "[--config CONFIG] [--format {text,json}]"
        ),
    )
    publish_rollback_parser.add_argument("name", help="publication name")
    publish_rollback_parser.add_argument("--to-revision", dest="to_revision", type=int, help="revision to reactivate")
    publish_rollback_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    publish_rollback_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    publish_rollback_parser.set_defaults(handler=_handle_publish_rollback)

    publish_cleanup_parser = publish_subparsers.add_parser(
        "cleanup",
        help="remove broken publication history entries and optionally prune selected inactive revisions",
        usage=(
            "amp publish cleanup [-h] name [--revision REVISIONS] "
            "[--config CONFIG] [--format {text,json}]"
        ),
    )
    publish_cleanup_parser.add_argument("name", help="publication name")
    publish_cleanup_parser.add_argument(
        "--revision",
        dest="revisions",
        action="append",
        type=int,
        help="inactive revision to remove in addition to auto-cleaned broken history (repeatable)",
    )
    publish_cleanup_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    publish_cleanup_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    publish_cleanup_parser.set_defaults(handler=_handle_publish_cleanup)

    publish_drop_parser = publish_subparsers.add_parser(
        "drop",
        help="remove a publication and optionally clean its revision tree",
        usage=(
            "amp publish drop [-h] name [--skip-cleanup] [--force-drop] "
            "[--config CONFIG] [--format {text,json}]"
        ),
    )
    publish_drop_parser.add_argument("name", help="publication name")
    publish_drop_parser.add_argument("--skip-cleanup", action="store_true", help="remove publication metadata and active link but leave revision directories on disk")
    publish_drop_parser.add_argument("--force-drop", action="store_true", help="drop publication metadata even if filesystem cleanup fails")
    publish_drop_parser.add_argument("--config", default="amp.toml", help="path to the AMP TOML config")
    publish_drop_parser.add_argument("--format", default="text", choices=("text", "json"), help="result output format")
    publish_drop_parser.set_defaults(handler=_handle_publish_drop)


def _handle_publish_list(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    config = load_bootstrapped_config(Path(args.config).resolve())
    selected_mirrors = (
        resolve_mirror_selector(config, str(args.for_mirror))
        if args.for_mirror
        else None
    )
    publications = list_publications(config, mirror_names=selected_mirrors)
    payload: dict[str, object] = {"publications": publications}
    if args.for_mirror:
        payload["mirror_selector"] = str(args.for_mirror)
        payload["selected_mirrors"] = selected_mirrors or []
    if args.format == "text":
        text = _render_collection_list_text(
            "publications",
            publications,
            details=args.details,
            summary_renderer=_render_publication_list_summary,
            context_lines=_mirror_selector_context_lines(args.for_mirror, selected_mirrors),
            detail_payload=payload,
        )
    else:
        text = json.dumps(payload, indent=2, sort_keys=True)
    _write_success(stdout, args.format, payload, text)
    return ExitCode.SUCCESS


def _handle_publish_show(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    config = load_bootstrapped_config(Path(args.config).resolve())
    payload = show_publication(config, args.name)
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_publish_revisions(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    del stderr
    config = load_bootstrapped_config(Path(args.config).resolve())
    payload = list_publication_revisions(config, args.name)
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_publish_apply(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    return _run_publish_command(
        args,
        stdout=stdout,
        stderr=stderr,
        command_name="publish.apply",
        require_existing=False,
        history_action="publish",
        operation_kind="publish_apply",
    )


def _handle_publish_switch(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    return _run_publish_command(
        args,
        stdout=stdout,
        stderr=stderr,
        command_name="publish.switch",
        require_existing=True,
        history_action="switch",
        operation_kind="publish_switch",
    )


def _run_publish_command(
    args: argparse.Namespace,
    *,
    stdout: TextIO,
    stderr: TextIO,
    command_name: str,
    require_existing: bool,
    history_action: str,
    operation_kind: str,
) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command=command_name,
        bootstrapped=True,
        stdout=stdout,
        stderr=stderr,
        log_context={"publication": args.name},
    ) as runtime:
        selected_snapshot_names = _selected_publish_snapshot_names(runtime.config, args)
        payload = publish_snapshot(
            runtime.config,
            publication_name=args.name,
            snapshot_name=None,
            snapshot_names=selected_snapshot_names,
            logger=runtime.logger,
            progress=runtime.progress(enabled=bool(getattr(args, "progress", False))),
            require_existing=require_existing,
            history_action=history_action,
            operation_kind=operation_kind,
        )
    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_publish_rollback(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="publish.rollback",
        bootstrapped=True,
        stdout=stdout,
        stderr=stderr,
        log_context={"publication": args.name},
    ) as runtime:
        payload = rollback_publication(
            runtime.config,
            publication_name=args.name,
            revision=args.to_revision,
            logger=runtime.logger,
        )

    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_publish_cleanup(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="publish.cleanup",
        bootstrapped=True,
        stdout=stdout,
        stderr=stderr,
        log_context={"publication": args.name},
    ) as runtime:
        payload = cleanup_publication_revisions(
            runtime.config,
            publication_name=args.name,
            revisions=list(args.revisions or []),
            logger=runtime.logger,
        )

    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _handle_publish_drop(args: argparse.Namespace, *, stdout: TextIO, stderr: TextIO) -> ExitCode:
    with open_operation_runtime(
        Path(args.config),
        command="publish.drop",
        bootstrapped=True,
        stdout=stdout,
        stderr=stderr,
        log_context={"publication": args.name},
    ) as runtime:
        payload = drop_publication(
            runtime.config,
            publication_name=args.name,
            skip_cleanup=bool(args.skip_cleanup),
            force_drop=bool(args.force_drop),
            logger=runtime.logger,
        )

    _write_success(stdout, args.format, payload, json.dumps(payload, indent=2, sort_keys=True))
    return ExitCode.SUCCESS


def _selected_publish_snapshot_names(
    config: AppConfig,
    args: argparse.Namespace,
) -> list[str]:
    explicit_snapshots = ([args.snapshot] if args.snapshot is not None else []) + list(
        args.snapshots or []
    )
    using_derived = bool(args.from_mirror) or bool(args.snapshot_suffix)
    if explicit_snapshots and using_derived:
        raise UsageError(
            "choose either explicit snapshot names or --from-mirror with --snapshot-suffix"
        )
    if bool(args.from_mirror) != bool(args.snapshot_suffix):
        raise UsageError(
            "--from-mirror and --snapshot-suffix must be provided together"
        )
    if args.from_mirror:
        selected_mirrors = resolve_mirror_selector(config, args.from_mirror)
        return [
            snapshot_name_for_mirror(mirror_name, str(args.snapshot_suffix))
            for mirror_name in selected_mirrors
        ]
    return explicit_snapshots


def _render_publication_list_summary(entry: dict[str, object]) -> str:
    suites = entry.get("suites")
    suite_value: object = (
        suites
        if isinstance(suites, list) and len(suites) > 1
        else entry.get("suite")
    )
    snapshots = entry.get("active_snapshots")
    snapshot_value: object = (
        snapshots
        if isinstance(snapshots, list) and snapshots
        else entry.get("active_snapshot")
    )
    return _render_summary_entry(
        str(entry["name"]),
        ("suite", suite_value),
        ("published", entry.get("published_at")),
        ("revision", entry.get("active_revision")),
        ("snapshots", snapshot_value),
    )
