#!/usr/bin/python3
"""Compile and validate NativeLab filesystem policy manifests."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import math
import os
import pwd
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from pathlib import Path
from typing import Any


POLICY_VERSION = 4
MANIFEST_VERSION = 3
# Load only the adjacent trusted module, never a module from cwd/PYTHONPATH.
_gpu_spec = importlib.util.spec_from_file_location("native_lab_gpu", Path(__file__).with_name("native_lab_gpu.py"))
assert _gpu_spec is not None and _gpu_spec.loader is not None
gpu = importlib.util.module_from_spec(_gpu_spec)
_gpu_spec.loader.exec_module(gpu)
_usb_spec = importlib.util.spec_from_file_location("native_lab_usb", Path(__file__).with_name("native_lab_usb.py"))
assert _usb_spec is not None and _usb_spec.loader is not None
usb = importlib.util.module_from_spec(_usb_spec)
_usb_spec.loader.exec_module(usb)

MAX_DENY_MATCHES = 8192
SYSTEM_READ_ONLY = (
    "/bin",
    "/sbin",
    "/usr",
    "/etc",
    "/lib",
    "/lib64",
    "/nix/store",
    "/run/current-system/sw",
)
PROTECTED_METADATA = (".git", ".agents", ".codex")
DEFAULT_DENY_GLOBS: tuple[str, ...] = ()
PRIVATE_MOUNT_ROOTS = ("/tmp", "/run", "/proc", "/dev")


class PolicyError(RuntimeError):
    pass


def fail(message: str) -> None:
    raise PolicyError(message)


def warn(message: str) -> None:
    print(f"native-lab-policy: warning: {message}", file=sys.stderr)


def reject_control_characters(value: str, label: str) -> None:
    if "\x00" in value or "\n" in value or "\r" in value:
        fail(f"{label} contains unsupported NUL or newline characters")


def is_within(path: str, root: str) -> bool:
    try:
        return os.path.commonpath((path, root)) == root
    except ValueError:
        return False


def overlaps(left: str, right: str) -> bool:
    return is_within(left, right) or is_within(right, left)


def expand_tilde(value: str, home: str, label: str) -> str:
    reject_control_characters(value, label)
    if value == "~":
        return home
    if value.startswith("~/"):
        return os.path.join(home, value[2:])
    if value.startswith("~"):
        fail(f"{label} uses unsupported user expansion: {value}")
    if not os.path.isabs(value):
        fail(f"{label} must be absolute or start with ~/: {value}")
    return os.path.normpath(value)


def real_home() -> tuple[str, str]:
    logical = pwd.getpwuid(os.getuid()).pw_dir
    if not logical or not os.path.isabs(logical):
        fail("cannot determine an absolute home directory from passwd")
    logical = os.path.normpath(logical)
    reject_control_characters(logical, "passwd home")
    canonical = os.path.realpath(logical)
    if logical == "/" or canonical == "/":
        fail("refusing to use / as the sandbox home")
    return logical, canonical


def checked_config_path(path: str, workspace: str, label: str) -> Path | None:
    reject_control_characters(path, label)
    if not os.path.isabs(path):
        fail(f"{label} must be absolute: {path}")
    normalized = os.path.normpath(path)
    if is_within(normalized, workspace):
        fail(f"{label} must not be inside the current workspace: {normalized}")
    try:
        metadata = os.lstat(normalized)
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(metadata.st_mode):
        fail(f"{label} must not be a symlink: {normalized}")
    if not stat.S_ISREG(metadata.st_mode):
        fail(f"{label} is not a regular file: {normalized}")
    if metadata.st_uid != os.getuid():
        fail(f"{label} is not owned by the current user: {normalized}")
    if metadata.st_mode & 0o022:
        fail(f"{label} is writable by group or others: {normalized}")
    canonical = os.path.realpath(normalized)
    if is_within(canonical, workspace):
        fail(f"{label} resolves inside the current workspace: {canonical}")
    return Path(canonical)


def load_toml(path: Path, label: str) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            value = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError) as error:
        fail(f"cannot parse {label} {path}: {error}")
    if not isinstance(value, dict):
        fail(f"{label} root must be a TOML table")
    return value


def expect_table(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        fail(f"{label} must be a TOML table")
    return value


def expect_bool(value: Any, label: str) -> bool:
    if not isinstance(value, bool):
        fail(f"{label} must be a boolean")
    return value


def expect_string(value: Any, label: str) -> str:
    if not isinstance(value, str):
        fail(f"{label} must be a string")
    reject_control_characters(value, label)
    return value


def expect_string_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        fail(f"{label} must be an array of strings")
    result = []
    for item in value:
        reject_control_characters(item, label)
        result.append(item)
    return result


HOST_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
DEV_ENV = frozenset("""
    PATH CMAKE_PREFIX_PATH PKG_CONFIG_PATH PKG_CONFIG_LIBDIR PKG_CONFIG_SYSROOT_DIR
    CXX_MODULE_PATH XDG_DATA_DIRS CC CXX CPP LD AR AS NM RANLIB STRIP OBJCOPY OBJDUMP
    CPPFLAGS CFLAGS CXXFLAGS LDFLAGS LDLIBS LIBS CMAKE_GENERATOR
    CMAKE_GENERATOR_PLATFORM CMAKE_GENERATOR_TOOLSET CMAKE_TOOLCHAIN_FILE
    CMAKE_BUILD_PARALLEL_LEVEL CTEST_PARALLEL_LEVEL PKG_CONFIG
""".split())
OPTIONAL_ENV = frozenset("""
    SDK_ROOT LD_LIBRARY_PATH LIBRARY_PATH CPATH C_INCLUDE_PATH CPLUS_INCLUDE_PATH
    GCC_EXEC_PREFIX COMPILER_PATH LLVM_DIR Clang_DIR VCPKG_ROOT CUDA_HOME CUDA_PATH
    ROCM_PATH HIP_PATH JAVA_HOME MAKEFLAGS
""".split())
PRIVATE_ENV = frozenset("""
    HOME TMPDIR XDG_RUNTIME_DIR XDG_DATA_HOME XDG_CACHE_HOME XDG_CONFIG_HOME
""".split())
BLOCKED_ENV = frozenset("""
    SSH_AUTH_SOCK DBUS_SESSION_BUS_ADDRESS DISPLAY WAYLAND_DISPLAY XAUTHORITY
    LD_PRELOAD LD_AUDIT BASH_ENV ENV
""".split())
ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def protected_env(name: str) -> bool:
    return name in PRIVATE_ENV or name in BLOCKED_ENV or name.startswith("NATIVE_LAB_")


def parse_environment(raw: Any) -> dict[str, Any]:
    table = expect_table(raw, "[environment]")
    if set(table) - {"inherit_dev", "inherit", "unset", "set"}:
        fail("unknown [environment] keys")
    inherit = expect_string_list(table.get("inherit", []), "environment.inherit")
    unset = expect_string_list(table.get("unset", []), "environment.unset")
    explicit = expect_table(table.get("set", {}), "[environment.set]")
    for name in (*inherit, *unset, *explicit):
        if not ENV_NAME.fullmatch(name):
            fail("invalid variable name in [environment]")
    for name, value in explicit.items():
        if not isinstance(value, str) or "\x00" in value:
            fail(f"environment.set.{name} must be a string without NUL")
    return {
        "default_allowlist": sorted(DEV_ENV) if expect_bool(
            table.get("inherit_dev", True), "environment.inherit_dev"
        ) else [],
        "inherit": sorted(set(inherit)),
        "unset": sorted(set(unset)),
        "set": explicit,
    }


def workload_environment(policy: dict[str, Any], caller: dict[str, str]) -> dict[str, str]:
    allowed = set(policy["default_allowlist"]) | set(policy["inherit"])
    values = {"PATH": HOST_PATH}
    values.update({name: caller[name] for name in allowed & caller.keys()})
    values.update(policy["set"])
    return {
        name: value for name, value in values.items()
        if not protected_env(name) and name not in policy["unset"]
    }


def read_caller_environment() -> dict[str, str]:
    return dict(
        os.fsdecode(record).split("=", 1)
        for record in sys.stdin.buffer.read().split(b"\0") if record
    )


def exec_workload(home: str, runtime: str, payload: str, command: list[str]) -> int:
    values, unset = json.loads(payload)
    environment = {
        name: os.environ[name] for name in ("USER", "LOGNAME", "SHELL", "LANG")
        if name in os.environ and name not in unset
    }
    environment.update({name: value for name, value in values.items() if not protected_env(name)})
    environment.update(HOME=home, TMPDIR="/tmp", XDG_RUNTIME_DIR=runtime)
    try:
        os.execvpe(command[0], command, environment)
    except OSError as error:
        print(f"native-lab: {command[0]}: {error.strerror}", file=sys.stderr)
        return 127 if isinstance(error, FileNotFoundError) else 126


def parse_native_config(
    path: Path | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    defaults: dict[str, Any] = {
        "environment": parse_environment({}),
        "gpu": {},
        "usb": {},
        "codex": {
            "import_trusted_projects": True,
            "config_path": "~/.codex/config.toml",
        },
        "filesystem": {
            "extra_read_only": [],
            "extra_trusted_project_deny_globs": [],
            "trusted_project_allow_paths": [],
        },
    }
    if path is None:
        return defaults, {"version": 1}

    raw = load_toml(path, "NativeLab config")
    allowed_root = {"version", "codex", "filesystem", "gpu", "usb", "environment"}
    unknown = sorted(set(raw) - allowed_root)
    if unknown:
        fail(f"unknown NativeLab config keys: {', '.join(unknown)}")
    version = raw.get("version", 1)
    if type(version) is not int or version not in {1, 2}:
        fail("NativeLab config version must be integer 1 or 2")

    codex = expect_table(raw.get("codex", {}), "[codex]")
    unknown = sorted(set(codex) - {"import_trusted_projects", "config_path"})
    if unknown:
        fail(f"unknown [codex] keys: {', '.join(unknown)}")
    filesystem = expect_table(raw.get("filesystem", {}), "[filesystem]")
    unknown = sorted(
        set(filesystem) - {"extra_read_only", "extra_trusted_project_deny_globs", "trusted_project_allow_paths"}
    )
    if unknown:
        fail(f"unknown [filesystem] keys: {', '.join(unknown)}")

    resolved = {
        "environment": parse_environment(raw.get("environment", {})),
        "gpu": gpu.parse_config(raw.get("gpu"), version),
        "usb": usb.parse_config(raw.get("usb"), version),
        "codex": {
            "import_trusted_projects": expect_bool(
                codex.get("import_trusted_projects", True),
                "codex.import_trusted_projects",
            ),
            "config_path": expect_string(
                codex.get("config_path", "~/.codex/config.toml"),
                "codex.config_path",
            ),
        },
        "filesystem": {
            "trusted_project_allow_paths": expect_string_list(
                filesystem.get("trusted_project_allow_paths", []),
                "filesystem.trusted_project_allow_paths",
            ),
            "extra_read_only": expect_string_list(
                filesystem.get("extra_read_only", []),
                "filesystem.extra_read_only",
            ),
            "extra_trusted_project_deny_globs": expect_string_list(
                filesystem.get("extra_trusted_project_deny_globs", []),
                "filesystem.extra_trusted_project_deny_globs",
            ),
        },
    }
    return resolved, {"version": version}


def canonical_existing(path: str) -> str | None:
    if not os.path.exists(path):
        return None
    return os.path.realpath(path)


def forbidden_home_root(path: str, home: str) -> bool:
    return path == "/" or is_within(home, path)


def conflicts_private_mount(path: str) -> bool:
    return any(overlaps(path, private) for private in PRIVATE_MOUNT_ROOTS)


def validate_deny_glob(pattern: str) -> str:
    reject_control_characters(pattern, "trusted-project deny glob")
    if not pattern:
        fail("trusted-project deny glob must not be empty")
    if pattern.startswith("!"):
        fail(f"trusted-project deny glob must not be a negation: {pattern}")
    if pattern.startswith("/"):
        fail(f"trusted-project deny glob must be relative: {pattern}")
    if ".." in pattern.split("/"):
        fail(f"trusted-project deny glob must not contain ..: {pattern}")
    return pattern


def identity(path: str, metadata: os.stat_result) -> dict[str, Any]:
    return {
        "path": path,
        "dev": metadata.st_dev,
        "ino": metadata.st_ino,
    }


def mask_for_existing(path: str, origin: str) -> dict[str, Any]:
    metadata = os.lstat(path)
    if stat.S_ISLNK(metadata.st_mode):
        fail(f"cannot mask symlink fail-closed: {path}")
    if stat.S_ISDIR(metadata.st_mode):
        kind = "directory"
    elif stat.S_ISREG(metadata.st_mode):
        kind = "file"
    else:
        fail(f"cannot mask unsupported filesystem object: {path}")
    result = identity(path, metadata)
    result.update({"kind": kind, "origin": origin})
    return result


def synthetic_marker_dir(runtime_root: str, path: str) -> Path:
    digest = hashlib.sha256(os.fsencode(path)).hexdigest()
    return Path(runtime_root, "synthetic-mounts", digest)


def process_identity_matches(pid: int, start_ticks: str) -> bool:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    closing = raw.rfind(") ")
    if closing < 0:
        return False
    fields = raw[closing + 2 :].split()
    return len(fields) > 19 and fields[19] == start_ticks


def process_identity_diagnostic(pid: int, start_ticks: str) -> str:
    try:
        raw = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return "PID not visible in this /proc (exited process or different PID namespace)"
    except PermissionError:
        return "permission denied reading holder /proc/stat"
    except OSError as error:
        return f"cannot read holder /proc/stat: {error}"
    closing = raw.rfind(") ")
    fields = raw[closing + 2:].split() if closing >= 0 else []
    if len(fields) <= 19:
        return "invalid holder /proc/stat"
    if fields[19] != start_ticks:
        return f"holder start_ticks mismatch: expected {start_ticks}, observed {fields[19]}"
    return "holder process identity changed during validation"


def read_marker(path: Path, expected_target: str) -> tuple[bool, dict[str, Any] | None]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            marker = json.load(handle)
    except (OSError, ValueError):
        return False, None
    if not isinstance(marker, dict) or marker.get("path") != expected_target:
        return False, marker if isinstance(marker, dict) else None
    pid = marker.get("pid")
    start_ticks = marker.get("start_ticks")
    if not isinstance(pid, int) or not isinstance(start_ticks, str):
        return False, marker
    return process_identity_matches(pid, start_ticks), marker


def validate_marker_target(marker: dict[str, Any], metadata: os.stat_result, path: Path) -> None:
    if marker.get("target_dev") != metadata.st_dev or marker.get("target_ino") != metadata.st_ino:
        fail(f"synthetic mount target identity changed for marker {path}")


def directory_is_empty(path: str) -> bool:
    try:
        with os.scandir(path) as entries:
            return next(entries, None) is None
    except OSError:
        return False


def inspect_synthetic_registry(runtime_root: str, target: str, read_only: bool = False) -> bool:
    marker_dir = synthetic_marker_dir(runtime_root, target)
    try:
        entries = list(marker_dir.iterdir())
    except FileNotFoundError:
        return False
    except OSError as error:
        fail(f"cannot inspect synthetic mount registry for {target}: {error}")
    active_markers: list[tuple[Path, dict[str, Any]]] = []
    saw_marker = False
    for marker_path in entries:
        if not marker_path.is_file() or marker_path.is_symlink():
            fail(f"unsafe synthetic mount registry entry: {marker_path}")
        saw_marker = True
        marker_active, marker = read_marker(marker_path, target)
        if marker is None or marker.get("path") != target:
            fail(f"invalid synthetic mount marker: {marker_path}")
        if marker_active:
            active_markers.append((marker_path, marker))
        elif not read_only:
            marker_path.unlink()
    if active_markers:
        if os.path.lexists(target):
            metadata = os.lstat(target)
            if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
                fail(f"active synthetic mount target changed type: {target}")
            if not directory_is_empty(target):
                fail(f"active synthetic mount target gained content: {target}")
            for marker_path, marker in active_markers:
                validate_marker_target(marker, metadata, marker_path)
        else:
            fail(f"active synthetic mount target disappeared: {target}")
        return True
    if saw_marker and os.path.lexists(target):
        metadata = os.lstat(target)
        if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
            fail(f"stale synthetic mount target changed type: {target}")
        if not directory_is_empty(target):
            fail(f"stale synthetic mount target gained content: {target}")
        if read_only:
            return True
        os.rmdir(target)
    if read_only:
        return False
    try:
        marker_dir.rmdir()
    except FileNotFoundError:
        pass
    except OSError as error:
        fail(f"cannot remove stale synthetic marker directory {marker_dir}: {error}")
    return False


def collect_trusted_projects(
    codex: dict[str, Any],
    home: str,
    home_canonical: str,
    workspace: str,
) -> list[str]:
    projects = codex.get("projects", {})
    if not isinstance(projects, dict):
        return []
    result: set[str] = set()
    for raw_path, settings in projects.items():
        if not isinstance(raw_path, str) or not isinstance(settings, dict):
            continue
        if settings.get("trust_level") != "trusted":
            continue
        try:
            logical = expand_tilde(raw_path, home, "Codex trusted project")
        except PolicyError as error:
            warn(str(error))
            continue
        if not os.path.isdir(logical):
            continue
        canonical = os.path.realpath(logical)
        if forbidden_home_root(canonical, home_canonical):
            warn(f"ignoring unsafe Codex trusted project root: {logical}")
            continue
        if conflicts_private_mount(canonical):
            warn(f"ignoring trusted project conflicting with private mounts: {canonical}")
            continue
        if is_within(canonical, workspace):
            continue
        result.add(canonical)
    return sorted(result)


def collect_read_only_roots(
    home: str,
    home_canonical: str,
    workspace: str,
    extra: list[str],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    configured: list[tuple[str, str]] = [
        (os.path.join(home, ".npm-global"), "default-user"),
        (os.path.join(home, ".npm"), "default-user"),
    ]
    configured.extend((expand_tilde(value, home, "extra_read_only"), "extra") for value in extra)

    resolved: list[dict[str, Any]] = []
    configured_state: list[dict[str, Any]] = []
    seen_destinations: set[str] = set()
    for destination, origin in configured:
        destination = os.path.normpath(destination)
        if destination in seen_destinations:
            continue
        seen_destinations.add(destination)
        source = canonical_existing(destination)
        comparison = source or destination
        if source is not None and (
            forbidden_home_root(source, home_canonical) or conflicts_private_mount(source)
        ):
            fail(f"read-only user path resolves to an unsafe root: {destination} -> {source}")
        if origin == "extra":
            if forbidden_home_root(comparison, home_canonical):
                fail(f"extra_read_only must not expose /, HOME, or an ancestor of HOME: {destination}")
            if conflicts_private_mount(comparison):
                fail(f"extra_read_only conflicts with a private sandbox mount: {destination}")
            if overlaps(comparison, workspace) or overlaps(destination, workspace):
                fail(f"extra_read_only overlaps the current workspace: {destination}")
        entry = {
            "destination": destination,
            "origin": origin,
            "present": source is not None,
            "source": source,
        }
        configured_state.append(entry)
        if source is not None:
            resolved.append(entry)
    resolved.sort(key=lambda item: (item["destination"], item["source"]))
    configured_state.sort(key=lambda item: item["destination"])
    return resolved, configured_state


def run_rg(rg: str, root: str, globs: list[str]) -> list[str]:
    if not globs:
        return []
    command = [rg, "--files", "--hidden", "--no-ignore", "--null"]
    for pattern in globs:
        command.extend(("--glob", pattern))
    command.extend(("--", root))
    try:
        completed = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)
    except OSError as error:
        fail(f"cannot run ripgrep for trusted project {root}: {error}")
    if completed.returncode == 1 and not completed.stderr:
        return []
    if completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", "replace").strip()
        fail(f"ripgrep deny scan failed for {root}: {detail or f'exit {completed.returncode}'}")
    paths: list[str] = []
    for raw in completed.stdout.split(b"\0"):
        if not raw:
            continue
        path = os.fsdecode(raw)
        if not os.path.isabs(path):
            path = os.path.join(root, path)
        path = os.path.normpath(path)
        if not is_within(path, root):
            fail(f"ripgrep returned a path outside trusted project {root}: {path}")
        paths.append(path)
    return paths


def collapse_masks(masks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique = {mask["path"]: mask for mask in masks}
    result: list[dict[str, Any]] = []
    directories: set[str] = set()
    for path in sorted(unique, key=lambda value: (value.count(os.sep), value)):
        if any(str(parent) in directories for parent in Path(path).parents):
            continue
        result.append(unique[path])
        if unique[path]["kind"] in {"directory", "missing-directory"}:
            directories.add(path)
    return result


def native_config_location(workspace: str, home: str) -> tuple[str, Path | None]:
    xdg_config_home = os.environ.get("XDG_CONFIG_HOME")
    if xdg_config_home:
        if not os.path.isabs(xdg_config_home):
            fail("XDG_CONFIG_HOME must be absolute when set")
        config_root = os.path.normpath(xdg_config_home)
        if overlaps(config_root, workspace) or overlaps(
            os.path.realpath(config_root), workspace
        ):
            fail("XDG_CONFIG_HOME must not overlap the current workspace")
    else:
        config_root = os.path.join(home, ".config")
    native_config_name = os.path.join(config_root, "native-lab", "config.toml")
    native_config_path = checked_config_path(native_config_name, workspace, "NativeLab config")
    return native_config_name, native_config_path


def compile_policy(workspace: str, rg: str, runtime_root: str, read_only: bool = False) -> dict[str, Any]:
    workspace = os.path.realpath(workspace)
    if not os.path.isdir(workspace):
        fail(f"workspace is not a directory: {workspace}")
    reject_control_characters(workspace, "workspace")
    home, home_canonical = real_home()

    native_config_name, native_config_path = native_config_location(workspace, home)
    native, native_meta = parse_native_config(native_config_path)

    codex_path_name = expand_tilde(native["codex"]["config_path"], home, "codex.config_path")
    codex_config_path = checked_config_path(codex_path_name, workspace, "Codex config")
    codex_config: dict[str, Any] = {}
    if native["codex"]["import_trusted_projects"] and codex_config_path is not None:
        codex_config = load_toml(codex_config_path, "Codex config")

    trusted_projects = collect_trusted_projects(
        codex_config, home, home_canonical, workspace
    )
    user_roots, configured_read_only = collect_read_only_roots(
        home,
        home_canonical,
        workspace,
        native["filesystem"]["extra_read_only"],
    )
    deny_globs = sorted(
        {
            validate_deny_glob(pattern)
            for pattern in (
                *DEFAULT_DENY_GLOBS,
                *native["filesystem"]["extra_trusted_project_deny_globs"],
            )
        }
    )

    allow_paths = sorted({
        os.path.realpath(expand_tilde(path, home, "filesystem.trusted_project_allow_paths"))
        for path in native["filesystem"]["trusted_project_allow_paths"]
    })
    for path in allow_paths:
        if forbidden_home_root(path, home_canonical) or conflicts_private_mount(path):
            fail(f"unsafe trusted-project exception: {path}")

    masks: list[dict[str, Any]] = []
    for name in PROTECTED_METADATA:
        path = os.path.join(workspace, name)
        if inspect_synthetic_registry(runtime_root, path, read_only):
            masks.append(
                {
                    "path": path,
                    "kind": "missing-directory",
                    "origin": "workspace-metadata",
                    "dev": None,
                    "ino": None,
                }
            )
            continue
        try:
            os.lstat(path)
        except FileNotFoundError:
            masks.append(
                {
                    "path": path,
                    "kind": "missing-directory",
                    "origin": "workspace-metadata",
                    "dev": None,
                    "ino": None,
                }
            )
        else:
            masks.append(mask_for_existing(path, "workspace-metadata"))

    match_count = 0
    for project in trusted_projects:
        for name in PROTECTED_METADATA:
            path = os.path.join(project, name)
            try:
                os.lstat(path)
            except FileNotFoundError:
                continue
            masks.append(mask_for_existing(path, "trusted-metadata"))
        # Whole explicitly allowed trees need no deny scan. Metadata above is
        # still masked, including when the exception names the project root.
        if any(is_within(project, allowed) for allowed in allow_paths):
            continue
        for path in run_rg(rg, project, deny_globs):
            if is_within(path, workspace):
                continue
            if any(is_within(path, allowed) for allowed in allow_paths):
                continue
            match_count += 1
            if match_count > MAX_DENY_MATCHES:
                fail(f"trusted-project deny globs matched more than {MAX_DENY_MATCHES} paths")
            masks.append(mask_for_existing(path, "trusted-deny"))

    masks = collapse_masks(masks)
    system_read_only = [
        {"source": path, "destination": path}
        for path in SYSTEM_READ_ONLY
        if os.path.lexists(path)
    ]
    manifest: dict[str, Any] = {
        "gpu": gpu.resolve(native["gpu"].get(workspace), workspace, home,
            [e["destination"] for e in system_read_only + user_roots] + trusted_projects),
        "usb": usb.resolve(native["usb"].get(workspace), workspace),
        "environment": native["environment"],
        "manifest_version": MANIFEST_VERSION,
        "policy_version": POLICY_VERSION,
        "profile": "default",
        "workspace": workspace,
        "home": {"logical": home, "canonical": home_canonical},
        "config": {
            "native_path": native_config_name,
            "native_present": native_config_path is not None,
            "native_version": native_meta["version"],
            "codex_path": codex_path_name,
            "codex_present": codex_config_path is not None,
            "import_trusted_projects": native["codex"]["import_trusted_projects"],
            "extra_read_only": sorted(native["filesystem"]["extra_read_only"]),
            "trusted_project_allow_paths": allow_paths,
            "extra_trusted_project_deny_globs": sorted(
                native["filesystem"]["extra_trusted_project_deny_globs"]
            ),
        },
        "roots": {
            "read_write": [workspace],
            "system_read_only": system_read_only,
            "user_read_only": user_roots,
            "configured_user_read_only": configured_read_only,
            "trusted_projects": trusted_projects,
        },
        "protected_metadata": sorted(PROTECTED_METADATA),
        "trusted_deny_globs": deny_globs,
        "masks": masks,
    }
    digest_input = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    manifest["policy_digest"] = hashlib.sha256(digest_input).hexdigest()
    return manifest


def atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        try:
            os.unlink(temporary_name)
        except OSError:
            pass
        raise


def canonical_manifest_bytes(manifest: dict[str, Any]) -> bytes:
    return (
        json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        + "\n"
    ).encode("utf-8")


def load_manifest(path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            manifest = json.load(handle)
    except (OSError, ValueError) as error:
        fail(f"cannot read policy manifest {path}: {error}")
    if not isinstance(manifest, dict):
        fail("policy manifest root is not an object")
    claimed = manifest.get("policy_digest")
    unsigned = dict(manifest)
    unsigned.pop("policy_digest", None)
    actual = hashlib.sha256(
        json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
            "utf-8"
        )
    ).hexdigest()
    if claimed != actual:
        fail("policy manifest digest mismatch")
    version_pair = (manifest.get("policy_version"), manifest.get("manifest_version"))
    if version_pair not in {(2, 1), (3, 2), (POLICY_VERSION, MANIFEST_VERSION)}:
        fail("unsupported policy/manifest version")
    for key in ("workspace", "profile"):
        expect_string(manifest.get(key), f"manifest {key}")
    if not os.path.isabs(manifest["workspace"]):
        fail("manifest workspace must be absolute")
    if version_pair in {(3, 2), (POLICY_VERSION, MANIFEST_VERSION)}:
        gpu.validate_schema(manifest.get("gpu"))
    if version_pair == (POLICY_VERSION, MANIFEST_VERSION):
        usb.validate_schema(manifest.get("usb"))
    return manifest


def ensure_registry_root(runtime_root: str) -> Path:
    root = Path(runtime_root, "synthetic-mounts")
    try:
        root.mkdir(mode=0o700, parents=False, exist_ok=True)
        metadata = root.lstat()
    except OSError as error:
        fail(f"cannot prepare synthetic mount registry {root}: {error}")
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
        fail(f"unsafe synthetic mount registry: {root}")
    if metadata.st_uid != os.getuid() or stat.S_IMODE(metadata.st_mode) != 0o700:
        fail(f"synthetic mount registry must be owned by the user with mode 0700: {root}")
    return root


def register_synthetics(
    manifest: dict[str, Any], runtime_root: str, session_id: str, pid: int, start_ticks: str
) -> None:
    if not session_id or "/" in session_id or session_id in {".", ".."}:
        fail("invalid session id for synthetic mount registry")
    registry_root = ensure_registry_root(runtime_root)
    for mask in manifest["masks"]:
        target = mask["path"]
        kind = mask["kind"]
        if kind != "missing-directory":
            metadata = os.lstat(target)
            if stat.S_ISLNK(metadata.st_mode):
                fail(f"protected path became a symlink before mount setup: {target}")
            if metadata.st_dev != mask["dev"] or metadata.st_ino != mask["ino"]:
                fail(f"protected path identity changed before mount setup: {target}")
            continue

        active = inspect_synthetic_registry(runtime_root, target)
        marker_dir = synthetic_marker_dir(runtime_root, target)
        marker_dir.mkdir(mode=0o700, exist_ok=True)
        marker_dir_metadata = marker_dir.lstat()
        if stat.S_ISLNK(marker_dir_metadata.st_mode) or not stat.S_ISDIR(
            marker_dir_metadata.st_mode
        ):
            fail(f"unsafe synthetic marker directory: {marker_dir}")
        if (
            marker_dir_metadata.st_uid != os.getuid()
            or stat.S_IMODE(marker_dir_metadata.st_mode) != 0o700
        ):
            fail(
                "synthetic marker directory must be owned by the user "
                f"with mode 0700: {marker_dir}"
            )
        marker_path = marker_dir / session_id
        marker = {
            "path": target,
            "pid": pid,
            "start_ticks": start_ticks,
            "session_id": session_id,
            "target_dev": None,
            "target_ino": None,
        }
        if not active:
            if os.path.lexists(target):
                fail(f"missing protected path appeared before mount setup: {target}")
            # A provisional marker makes a crash between mkdir and the final
            # marker recoverable on the next locked policy resolution.
            atomic_write(marker_path, canonical_manifest_bytes(marker))
            try:
                os.mkdir(target, mode=0o700)
            except OSError as error:
                fail(f"cannot create protected synthetic mountpoint {target}: {error}")
        metadata = os.lstat(target)
        if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISDIR(metadata.st_mode):
            fail(f"unsafe synthetic mount target: {target}")
        if not directory_is_empty(target):
            fail(f"synthetic mount target is not empty: {target}")

        target_metadata = os.lstat(target)
        marker["target_dev"] = target_metadata.st_dev
        marker["target_ino"] = target_metadata.st_ino
        atomic_write(marker_path, canonical_manifest_bytes(marker))

    try:
        registry_root.rmdir()
    except OSError:
        pass


def unregister_synthetics(
    manifest: dict[str, Any], runtime_root: str, session_id: str
) -> None:
    for mask in manifest["masks"]:
        if mask["kind"] != "missing-directory":
            continue
        target = mask["path"]
        marker_dir = synthetic_marker_dir(runtime_root, target)
        marker_path = marker_dir / session_id
        try:
            marker_path.unlink()
        except FileNotFoundError:
            pass
        try:
            remaining = list(marker_dir.iterdir())
        except FileNotFoundError:
            continue
        active_remaining = False
        for other in remaining:
            is_active, marker = read_marker(other, target)
            if marker is None or marker.get("path") != target:
                fail(f"invalid synthetic mount marker: {other}")
            if is_active:
                active_remaining = True
                if os.path.lexists(target):
                    validate_marker_target(marker, os.lstat(target), other)
            else:
                other.unlink()
        if active_remaining:
            continue
        if os.path.lexists(target):
            metadata = os.lstat(target)
            if not stat.S_ISDIR(metadata.st_mode) or stat.S_ISLNK(metadata.st_mode):
                fail(f"synthetic mount target changed type: {target}")
            if not directory_is_empty(target):
                fail(f"synthetic mount target gained content: {target}")
            os.rmdir(target)
        try:
            marker_dir.rmdir()
        except FileNotFoundError:
            pass
        except OSError as error:
            fail(f"cannot remove synthetic marker directory {marker_dir}: {error}")


def append_arg(buffer: bytearray, *values: object) -> None:
    for value in values:
        encoded = str(value).encode("utf-8")
        if b"\0" in encoded:
            fail("cannot encode a NUL byte in bwrap arguments")
        buffer.extend(encoded)
        buffer.append(0)


def emit_bwrap(manifest: dict[str, Any], mask_source: str) -> tuple[bytes, bytes]:
    if manifest.get("policy_version") != POLICY_VERSION or manifest.get("manifest_version") != MANIFEST_VERSION:
        fail("old manifests may only be inspected or stopped")
    resources = manifest["gpu"]
    gpu.revalidate(resources)
    usb_resources = manifest["usb"]
    usb.revalidate(usb_resources)
    for mount in resources["readonly_mounts"]:
        source = mount["source"]
        if os.path.realpath(source) != source or not os.path.isdir(source):
            fail(f"GPU mount source identity changed: {source}")
    for link in resources["symlinks"]:
        if os.path.realpath(link["path"]) != link["target"]:
            fail(f"GPU runtime symlink changed: {link['path']}")
    args = bytearray()
    synthetic = bytearray()
    home = manifest["home"]["logical"]
    uid = os.getuid()
    append_arg(args, "--tmpfs", "/")
    append_arg(args, "--dev", "/dev")
    append_arg(args, "--perms", "1777", "--tmpfs", "/dev/shm")
    append_arg(args, "--perms", "1777", "--tmpfs", "/tmp")
    append_arg(args, "--perms", "755", "--tmpfs", "/run")
    append_arg(args, "--perms", "700", "--tmpfs", home)
    append_arg(args, "--dir", "/run/user", "--dir", f"/run/user/{uid}")
    append_arg(args, "--chmod", "0700", f"/run/user/{uid}")

    roots = manifest["roots"]
    readonly = (
        roots["system_read_only"] + roots["user_read_only"]
        + [{"source": project, "destination": project} for project in roots["trusted_projects"]]
        + resources["readonly_mounts"] + usb_resources["readonly_mounts"]
    )
    mounted: set[str] = set()
    for entry in readonly:
        source, destination = entry["source"], entry["destination"]
        # Only prune identity mappings. Masks below replace the contents and
        # must remain even when their parent is already read-only.
        if source == destination:
            if destination in mounted or any(str(parent) in mounted for parent in Path(destination).parents):
                continue
            mounted.add(destination)
        else:
            # A remapped subtree can invalidate earlier identity coverage.
            mounted.clear()
        append_arg(args, "--ro-bind", entry["source"], entry["destination"])
    for link in resources["symlinks"]:
        append_arg(args, "--symlink", link["target"], link["path"])
    if resources["nodes"]:
        append_arg(args, "--dir", "/dev/dri")
    for node in resources["nodes"]:
        append_arg(args, "--dev-bind", node["path"], node["path"])
    usb_dirs = set()
    for node in usb_resources["nodes"]:
        for directory in ("/dev/bus", "/dev/bus/usb", str(Path(node["path"]).parent)):
            if directory not in usb_dirs:
                append_arg(args, "--dir", directory)
                usb_dirs.add(directory)
        append_arg(args, "--dev-bind", node["path"], node["path"])
    workspace = manifest["workspace"]
    append_arg(args, "--bind", workspace, workspace)

    for mask in manifest["masks"]:
        path = mask["path"]
        if mask["kind"] in {"directory", "missing-directory"}:
            append_arg(args, "--perms", "000", "--tmpfs", path, "--remount-ro", path)
        elif mask["kind"] == "file":
            append_arg(args, "--ro-bind", mask_source, path)
        else:
            fail(f"unknown mask kind in manifest: {mask['kind']}")
        if mask["kind"] == "missing-directory":
            append_arg(synthetic, path)
    return bytes(args), bytes(synthetic)


def summary_lines(manifest: dict[str, Any]) -> str:
    roots = manifest["roots"]
    ro_roots = [
        *(entry["destination"] for entry in roots["system_read_only"]),
        *(entry["destination"] for entry in roots["user_read_only"]),
        *roots["trusted_projects"],
    ]
    lines = [
        f"policy_digest={manifest['policy_digest']}",
        f"home={manifest['home']['logical']}",
        f"read_write_root_count={len(roots['read_write'])}",
        f"read_only_root_count={len(ro_roots)}",
        f"trusted_project_count={len(roots['trusted_projects'])}",
    ]
    lines.extend(f"read_write_root={path}" for path in roots["read_write"])
    lines.extend(f"read_only_root={path}" for path in ro_roots)
    lines.extend(f"trusted_project={path}" for path in roots["trusted_projects"])
    return "\n".join(lines) + "\n"


def private_session_file(path: Path, directory: bool = False) -> None:
    metadata = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
        fail(f"unsafe session {'directory' if directory else 'file'}: {path}")


def read_session_info(path: Path) -> dict[str, str]:
    private_session_file(path)
    values: dict[str, str] = {}
    for line in path.read_text().splitlines():
        key, separator, value = line.partition("=")
        if not separator:
            fail(f"invalid session metadata: {path}")
        # Repeated root summary entries are informational, not identity fields.
        if key in {"read_only_root", "read_write_root", "trusted_project"}:
            continue
        if key in values:
            fail(f"duplicate session identity field: {path}: {key}")
        values[key] = value
    return values


def session_record(directory: Path, workspace: str, daemon: str) -> dict[str, Any] | None:
    private_session_file(directory.parent, True)
    private_session_file(directory, True)
    if not re.fullmatch(r"[0-9a-f]{24}", directory.name):
        fail("invalid session directory name")
    info = read_session_info(directory / "session.info")
    if info.get("workspace") != workspace:
        return None
    private_session_file(directory / "resolved-policy.json")
    manifest = load_manifest(directory / "resolved-policy.json")
    version = str(manifest["policy_version"])
    digest = manifest["policy_digest"]
    profile = manifest["profile"]
    if (manifest["workspace"] != workspace or profile != "default" or
        info.get("policy_digest") != digest or info.get("policy_version") != version or
        info.get("profile") != profile):
        fail(f"inconsistent session metadata: {directory}")
    calculated = hashlib.sha256("\0".join((workspace, profile, version, digest)).encode()).hexdigest()[:24]
    if directory.name != calculated:
        fail(f"session hash directory mismatch: {directory}")
    holder = read_session_info(directory / "holder.pid")
    if set(holder) != {"pid", "start_ticks", "session_id"} or holder["session_id"] != directory.name:
        fail(f"invalid holder metadata: {directory}")
    if not holder["pid"].isdigit() or int(holder["pid"]) <= 1 or not holder["start_ticks"].isdigit():
        fail(f"invalid holder PID/start time: {directory}")
    if info.get("holder_pid") != holder["pid"]:
        fail(f"holder PID metadata mismatch: {directory}")
    pid = int(holder["pid"])
    record = dict(session_id=directory.name, policy_digest=digest, policy_version=version,
                  pid=pid, start_ticks=holder["start_ticks"], state="stale")
    if not process_identity_matches(pid, holder["start_ticks"]):
        record["reason"] = process_identity_diagnostic(pid, holder["start_ticks"])
        return record
    expected = {
        "--workspace": workspace, "--session-dir": str(directory),
        "--session-id": directory.name, "--profile": profile,
        "--policy-version": version, "--policy-digest": digest,
        "--policy-file": str(directory / "resolved-policy.json"),
        "--policy-helper": str(Path(daemon).with_name("native-lab-policy.py")),
        "--runtime-root": str(directory.parent),
    }
    argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    if argv and argv[-1] == b"":
        argv.pop()
    argv_text = [os.fsdecode(a) for a in argv]
    # Executed shell script: interpreter, script, then exact option/value pairs.
    if len(argv_text) != 2 + 2 * len(expected) or argv_text[1] != daemon:
        fail(f"holder argv identity mismatch: expected daemon {daemon!r}, observed {argv_text[1:2]!r}; check CLI/MCP installation paths")
    actual = dict(zip(argv_text[2::2], argv_text[3::2]))
    if actual != expected or not process_identity_matches(pid, holder["start_ticks"]):
        fail(f"holder argv/start-time identity mismatch: {directory}")
    record["state"] = "active"
    return record


def list_sessions(runtime_root: str, workspace: str, daemon: str) -> list[dict[str, Any]]:
    root = Path(runtime_root)
    if not root.exists():
        return []
    private_session_file(root, True)
    records = []
    for directory in sorted(root.iterdir()):
        if not re.fullmatch(r"[0-9a-f]{24}", directory.name):
            continue
        # Empty/stopped session directories intentionally retain their lock/log.
        if not os.path.lexists(directory / "session.info"):
            continue
        try:
            record = session_record(directory, workspace, daemon)
            if record is not None:
                records.append(record)
        except (OSError, PolicyError, gpu.GPUError, usb.USBError) as error:
            warn(f"session not eligible for signaling: {directory.name}: {error}")
            records.append(dict(session_id=directory.name, state="unverifiable", policy_digest="-", policy_version="-"))
    return records



def doctor_env(workspace: str) -> int:
    workspace = os.path.realpath(workspace)
    home, canonical_home = real_home()
    _, path = native_config_location(workspace, home)
    config, _ = parse_native_config(path)
    policy = config["environment"]
    caller = read_caller_environment()
    effective = workload_environment(policy, caller)
    explicit = set(policy["inherit"])
    allowed = explicit | set(policy["default_allowlist"])
    names = DEV_ENV | OPTIONAL_ENV | PRIVATE_ENV | BLOCKED_ENV | explicit | set(policy["set"]) | set(policy["unset"])
    names |= {name for name in caller if name.startswith("NATIVE_LAB_")}
    print("Native Lab — Development environment")
    for name in sorted(names):
        if name in PRIVATE_ENV:
            status = "Sandbox private"
        elif protected_env(name):
            status = "Blocked"
        elif name in policy["unset"]:
            status = "Unset by policy"
        elif name in policy["set"]:
            status = "Explicit value"
        elif name in allowed and name in caller:
            status = "Explicitly allowed (inherited)" if name in explicit else "Inherited"
        elif name in effective:
            status = "Sandbox default"
        elif name in allowed:
            status = "Not set"
        else:
            status = "Not allowed"
        print(f"{name:<28} {status}")
    roots, configured = collect_read_only_roots(
        home, canonical_home, workspace, config["filesystem"]["extra_read_only"]
    )
    visible = [workspace, *SYSTEM_READ_ONLY, *(entry["destination"] for entry in roots)]
    extras = [entry for entry in configured if entry["origin"] == "extra"]
    if extras:
        present = sum(entry["present"] for entry in extras)
        print(f"Configured extra prefixes: {present} authorized read-only, {len(extras) - present} missing")
    path_variables = (
        "SDK_ROOT", "PATH", "CMAKE_PREFIX_PATH", "PKG_CONFIG_PATH", "PKG_CONFIG_LIBDIR",
        "PKG_CONFIG_SYSROOT_DIR", "CXX_MODULE_PATH", "XDG_DATA_DIRS", "LD_LIBRARY_PATH",
    )
    for name in path_variables:
        if name not in effective:
            continue
        paths = [os.path.normpath(p) for p in effective[name].split(os.pathsep) if os.path.isabs(p)]
        missing = sum(not os.path.exists(p) for p in paths)
        uncovered = sum(os.path.exists(p) and not any(is_within(p, root) for root in visible) for p in paths)
        if missing or uncovered:
            print(f"{name:<28} {missing} missing on host, {uncovered} outside checked mounts")
    print("Path checks cover workspace, system and user read-only roots. Runtime mounts were not probed.")
    return 0


def doctor_gpu(workspace: str) -> int:
    """Read-only diagnostics: do not run compile_policy/registry recovery here."""
    workspace = os.path.realpath(workspace)
    home, home_canonical = real_home()
    root = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    if not os.path.isabs(root) or overlaps(os.path.realpath(root), workspace):
        fail("XDG_CONFIG_HOME must be absolute and outside the workspace")
    config = checked_config_path(os.path.join(root, "native-lab/config.toml"), workspace, "NativeLab config")
    native, _ = parse_native_config(config)
    request = native["gpu"].get(workspace)
    print(f"Workspace:       {workspace}")
    if request is None or not request["features"]:
        print("GPU:             disabled (no active workspace authorization)")
        return 0
    read_only, _ = collect_read_only_roots(home, home_canonical, workspace, native["filesystem"]["extra_read_only"])
    covered = [p for p in SYSTEM_READ_ONLY if os.path.exists(p)] + [e["destination"] for e in read_only]
    resources = gpu.resolve(request, workspace, home, covered)
    print("\n".join(gpu.summary(resources)))
    print("Host device open: OK (O_RDWR; namespace/SSH access not yet tested)")
    print("Sandbox mounts/runtime: not tested; use doctor gpu --session on an existing session")
    visible = covered + [m["destination"] for m in resources["readonly_mounts"]] + [workspace]
    # ldconfig -p reads the host cache. Its binary comes from fixed system paths.
    ldconfig = next((p for p in ("/usr/sbin/ldconfig", "/sbin/ldconfig") if os.path.isfile(p)), None)
    if ldconfig and not is_within(os.path.realpath(ldconfig), workspace):
        result = subprocess.run([ldconfig, "-p"], capture_output=True, text=True,
            env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}, timeout=10, check=False)
        wanted = ("libvulkan.so", "libvulkan_radeon", "libEGL.so", "libEGL_mesa", "libGLX_mesa", "libhsa-runtime64", "libamdhip64")
        for name in wanted:
            entries = [line.strip() for line in result.stdout.splitlines() if line.strip().split(" ")[0].startswith(name)]
            if not entries:
                print(f"Library:         {name}: absent from host cache (workspace runtime may supply it)")
            for line in entries:
                path = line.rsplit(" => ", 1)[-1]
                target = os.path.realpath(path)
                accessible = os.path.isfile(target) and any(is_within(target, p) for p in visible)
                print(f"Library:         {path}: {'covered' if accessible else 'not covered/missing; authorize its runtime root explicitly'}")
    for directory in ("/usr/share/vulkan/icd.d", "/etc/vulkan/icd.d", "/usr/share/glvnd/egl_vendor.d", "/etc/glvnd/egl_vendor.d", "/etc/OpenCL/vendors"):
        files = sorted(Path(directory).glob("*"))
        print(f"Driver manifests: {directory}: {', '.join(p.name for p in files) or 'absent/empty'}")
        for path in files:
            if path.suffix != ".json":
                continue
            try:
                library = json.loads(path.read_text())["ICD"]["library_path"]
                print(f"  {path.name}: implementation {library}")
                if os.path.isabs(library) and not any(is_within(os.path.realpath(library), p) for p in visible):
                    print("  implementation is outside mounted roots")
            except (OSError, ValueError, KeyError, TypeError):
                print(f"  invalid/unreadable driver manifest: {path}")
    return 0


def doctor_usb(workspace: str) -> int:
    """Independent diagnostics; no session creation or permission changes."""
    workspace = os.path.realpath(workspace)
    home, _ = real_home()
    root = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    if not os.path.isabs(root) or overlaps(root, workspace) or overlaps(os.path.realpath(root), workspace):
        fail("XDG_CONFIG_HOME must be absolute and outside the workspace")
    config = checked_config_path(os.path.join(root, "native-lab/config.toml"), workspace, "NativeLab config")
    native, _ = parse_native_config(config)
    request = native["usb"].get(workspace)
    print(f"Workspace:       {workspace}")
    if not request or not request["devices"]:
        print("USB:             disabled (no workspace authorization)")
        return 0
    print("USB policy:      authorized; shared; disconnect stops session")
    result = 0
    # Check each rule so one missing device does not hide other problems.
    for rule in request['devices']:
        try:
            resources = usb.resolve(dict(devices=[rule]))
            print("\n".join(usb.summary(resources)))
            if resources['nodes']:
                print(f"USB host open:   OK ({rule['name']}; identity and O_RDWR)")
        except (usb.USBError, OSError, ValueError) as error:
            print(f"USB device:      FAILED ({rule['name']}): {error}")
            if isinstance(error, PermissionError):
                print("USB permissions: check host udev rules, groups or ACLs; NativeLab does not modify them")
            result = 1
    resources = None
    try:
        resources = usb.resolve(request)
    except (usb.USBError, OSError, ValueError) as error:
        print(f"USB selection:   FAILED: {error}")
        result = 1
    if resources is not None and not resources['nodes']:
        print("USB:             disabled (all optional devices absent)")
    else:
        try:
            import pyudev
            monitor = pyudev.Monitor.from_netlink(pyudev.Context())
            monitor.filter_by('usb', 'usb_device')
            monitor.start()
            print("USB watcher:     OK (pyudev monitor initialized)")
        except (ImportError, OSError, ValueError) as error:
            print(f"USB watcher:     FAILED: {error}; install system python3-pyudev / check udev")
            result = 1
        import ctypes
        try:
            ctypes.CDLL('libusb-1.0.so.0')
            print("USB library:     OK (libusb-1.0.so.0)")
        except OSError as error:
            print(f"USB library:     NOT TESTED: {error}; install the system libusb-1.0 runtime")
            result = 1
    print("USB sandbox:     NOT TESTED; use doctor usb --session with an existing session")
    return result


def main() -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)

    resolve = subparsers.add_parser("resolve")
    resolve.add_argument("--workspace", required=True)
    resolve.add_argument("--rg", required=True)
    resolve.add_argument("--runtime-root", required=True)
    resolve.add_argument("--output", required=True)

    verify = subparsers.add_parser("verify")
    verify.add_argument("--policy", required=True)
    verify.add_argument("--workspace", required=True)
    verify.add_argument("--policy-version", required=True, type=int)
    verify.add_argument("--policy-digest", required=True)

    emit = subparsers.add_parser("emit-bwrap")
    emit.add_argument("--policy", required=True)
    emit.add_argument("--mask-source", required=True)
    emit.add_argument("--args-output", required=True)
    emit.add_argument("--synthetic-output", required=True)

    summary = subparsers.add_parser("summary")
    summary.add_argument("--policy", required=True)

    gpu_summary = subparsers.add_parser("gpu-summary")
    gpu_summary.add_argument("--policy", required=True)
    validate_gpu = subparsers.add_parser("validate-gpu")
    validate_gpu.add_argument("--policy", required=True)
    for command in ("usb-summary", "validate-usb"):
        subparsers.add_parser(command).add_argument("--policy", required=True)
    subparsers.add_parser("doctor-usb").add_argument("--workspace", required=True)
    subparsers.add_parser("usb-watch-summary").add_argument("--state", required=True)
    watch_check = subparsers.add_parser("check-usb-watch")
    watch_check.add_argument("--policy", required=True)
    watch_check.add_argument("--state", required=True)

    doctor = subparsers.add_parser("doctor-gpu")
    doctor.add_argument("--workspace", required=True)
    fingerprint = subparsers.add_parser("fingerprint")
    fingerprint.add_argument("--workspace", required=True)
    fingerprint.add_argument("--rg", required=True)
    fingerprint.add_argument("--runtime-root", required=True)
    sessions = subparsers.add_parser("sessions")
    sessions.add_argument("--runtime-root", required=True)
    sessions.add_argument("--workspace", required=True)
    sessions.add_argument("--daemon", required=True)
    sessions.add_argument("--nul", action="store_true")
    sessions.add_argument("--current-digest", default="")
    holder_check = subparsers.add_parser("holder-check")
    holder_check.add_argument("--diagnose", action="store_true")
    holder_check.add_argument("--session-dir", required=True)
    holder_check.add_argument("--workspace", required=True)
    holder_check.add_argument("--daemon", required=True)
    holder_check.add_argument("--pid", required=True, type=int)
    holder_check.add_argument("--start-ticks", required=True)
    holder_check.add_argument("--session-id", required=True)
    holder_check.add_argument("--policy-digest", required=True)

    value = subparsers.add_parser("value")
    value.add_argument("--policy", required=True)
    value.add_argument("--key", required=True, choices=("home", "gpu-enabled", "usb-enabled"))

    register = subparsers.add_parser("register-synthetics")
    register.add_argument("--policy", required=True)
    register.add_argument("--runtime-root", required=True)
    register.add_argument("--session-id", required=True)
    register.add_argument("--pid", required=True, type=int)
    register.add_argument("--start-ticks", required=True)

    unregister = subparsers.add_parser("unregister-synthetics")
    unregister.add_argument("--policy", required=True)
    unregister.add_argument("--runtime-root", required=True)
    unregister.add_argument("--session-id", required=True)

    subparsers.add_parser("doctor-env").add_argument("--workspace", required=True)
    subparsers.add_parser("workload-environment").add_argument("--policy", required=True)
    workload = subparsers.add_parser("exec-workload")
    workload.add_argument("home")
    workload.add_argument("runtime")
    workload.add_argument("payload")
    workload.add_argument("argv", nargs=argparse.REMAINDER)

    args = parser.parse_args()
    if args.command == "doctor-env":
        return doctor_env(args.workspace)
    if args.command == "exec-workload":
        if not args.argv:
            fail("missing workload command")
        return exec_workload(args.home, args.runtime, args.payload, args.argv)
    if args.command == "workload-environment":
        manifest = load_manifest(Path(args.policy))
        values = workload_environment(manifest["environment"], read_caller_environment())
        print(shlex.quote(json.dumps([values, manifest["environment"]["unset"]])))
        return 0
    if args.command == "usb-watch-summary":
        if not Path(args.state).exists():
            return 0
        private_session_file(Path(args.state))
        state = json.loads(Path(args.state).read_text())
        if not isinstance(state, dict):
            fail("invalid USB watcher state")
        status = state.get('state', 'unknown')
        if status == 'ready' and not process_identity_matches(state.get('pid', 0), state.get('start_ticks', '')):
            status = 'stopped unexpectedly'
        print(f"USB watcher:     {status}")
        if state.get('reason'):
            print(f"USB reason:      {state['reason']}")
        return 0
    if args.command == "doctor-usb":
        return doctor_usb(args.workspace)
    if args.command == "doctor-gpu":
        return doctor_gpu(args.workspace)
    if args.command == "fingerprint":
        manifest = compile_policy(args.workspace, args.rg, args.runtime_root, read_only=True)
        print(manifest["policy_digest"])
        print(manifest["home"]["logical"])
        return 0
    if args.command == "sessions":
        records = list_sessions(args.runtime_root, os.path.realpath(args.workspace), args.daemon)
        for record in records:
            if args.nul:
                if record["state"] != "unverifiable":
                    sys.stdout.buffer.write((record["session_id"] + "\0" + record["policy_digest"] + "\0" + record["policy_version"] + "\0").encode())
            elif record["policy_digest"] != args.current_digest:
                print(f"Other session:   {record['session_id']} {record['state']} policy={record['policy_version']} digest={record['policy_digest']}")
                state_path = Path(args.runtime_root, record['session_id'], 'usb-watch.json')
                if state_path.exists():
                    try:
                        private_session_file(state_path)
                        state = json.loads(state_path.read_text())
                        if isinstance(state, dict) and state.get('state') == 'revoked':
                            print(f"USB revoked:     {state.get('reason', 'unknown')}")
                    except (OSError, ValueError, PolicyError):
                        pass
        return int(any(r["state"] == "unverifiable" for r in records))
    if args.command == "holder-check":
        reason = "verified"
        try:
            record = session_record(Path(args.session_dir), args.workspace, args.daemon)
            if not record:
                reason = "workspace does not match saved session"
            elif record["state"] != "active":
                reason = record.get("reason", "holder is not active")
            else:
                for key, value in {"pid": args.pid, "start_ticks": args.start_ticks,
                                   "session_id": args.session_id, "policy_digest": args.policy_digest}.items():
                    if record[key] != value:
                        reason = f"requested {key} does not match saved session"
                        break
        except (PolicyError, gpu.GPUError, usb.USBError, OSError) as error:
            reason = str(error)
        valid = reason == "verified"
        if args.diagnose:
            namespaces = {}
            for name in ("pid", "mnt", "user"):
                try:
                    namespaces[name] = os.readlink(f"/proc/self/ns/{name}")
                except OSError as error:
                    namespaces[name] = str(error)
            print(json.dumps(dict(valid=valid, reason=reason, observer_pid=os.getpid(),
                                  observer_uid=os.getuid(), namespaces=namespaces,
                                  expected_daemon=args.daemon)))
        elif not valid:
            print(f"native-lab-policy: {reason}", file=sys.stderr)
        return int(not valid)
    if args.command == "resolve":
        lock_path = Path(args.runtime_root, "policy-mount.lock")
        with lock_path.open("a+b") as lock:
            os.chmod(lock_path, 0o600)
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            manifest = compile_policy(args.workspace, args.rg, args.runtime_root)
            atomic_write(Path(args.output), canonical_manifest_bytes(manifest))
        print(manifest["policy_digest"])
        return 0

    manifest = load_manifest(Path(args.policy))
    if args.command == "verify":
        if manifest.get("policy_version") != POLICY_VERSION:
            fail("old manifests may only be inspected or stopped")
        if manifest.get("workspace") != os.path.realpath(args.workspace):
            fail("policy manifest workspace mismatch")
        if manifest.get("policy_version") != args.policy_version:
            fail("policy manifest version mismatch")
        if manifest.get("policy_digest") != args.policy_digest:
            fail("policy manifest digest does not match daemon argument")
        return 0
    if args.command == "check-usb-watch":
        private_session_file(Path(args.state))
        state = json.loads(Path(args.state).read_text())
        if not isinstance(state, dict):
            fail("invalid USB watcher state")
        if state.get("state") != "ready" or state.get("policy_digest") != manifest["policy_digest"]:
            fail(f"USB watcher unavailable/revoked: {state.get('reason', 'not ready')}")
        heartbeat = state.get('heartbeat')
        if (type(heartbeat) not in (int, float) or not math.isfinite(heartbeat)
                or not 0 <= time.monotonic() - heartbeat <= 5):
            fail("USB watcher heartbeat expired or invalid")
        pid, ticks = state.get('pid'), state.get('start_ticks')
        if type(pid) is not int or pid <= 1 or not isinstance(ticks, str) or not process_identity_matches(pid, ticks):
            fail("USB watcher is no longer running")
        expected = ["-I", str(Path(__file__).with_name("native-lab-usb-watch.py")),
                    "--policy", args.policy, "--state", args.state,
                    "--parent-pid", str(state.get("parent_pid")), "--parent-start", str(state.get("parent_start"))]
        argv = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        if [os.fsdecode(a) for a in argv[1:-1]] != expected or not process_identity_matches(pid, ticks):
            fail("USB watcher process identity mismatch")
        return 0
    if args.command == "usb-summary":
        print("\n".join(usb.summary(manifest.get("usb", usb.disabled()))))
        return 0
    if args.command == "validate-usb":
        usb.revalidate(manifest.get("usb", usb.disabled()))
        return 0
    if args.command == "gpu-summary":
        print("\n".join(gpu.summary(manifest.get("gpu", gpu.disabled()))))
        return 0
    if args.command == "validate-gpu":
        gpu.revalidate(manifest.get("gpu", gpu.disabled()))
        return 0
    if args.command == "emit-bwrap":
        bwrap_args, synthetic = emit_bwrap(manifest, args.mask_source)
        atomic_write(Path(args.args_output), bwrap_args)
        atomic_write(Path(args.synthetic_output), synthetic)
        return 0
    if args.command == "summary":
        sys.stdout.write(summary_lines(manifest))
        return 0
    if args.command == "value":
        if args.key == "home":
            print(manifest["home"]["logical"])
            return 0
        if args.key == "usb-enabled":
            print(int(bool(manifest.get("usb", usb.disabled())["nodes"])))
            return 0
        if args.key == "gpu-enabled":
            print(int(manifest.get("gpu", gpu.disabled())["provider"] != "none"))
            return 0
    if args.command == "register-synthetics":
        register_synthetics(
            manifest, args.runtime_root, args.session_id, args.pid, args.start_ticks
        )
        return 0
    if args.command == "unregister-synthetics":
        unregister_synthetics(manifest, args.runtime_root, args.session_id)
        return 0
    fail(f"unknown command: {args.command}")
    return 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (PolicyError, gpu.GPUError, usb.USBError, OSError) as error:
        print(f"native-lab-policy: {error}", file=sys.stderr)
        raise SystemExit(1)
