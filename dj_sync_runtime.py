"""Stdlib platform paths, tool discovery, and cooperative worker cancellation.

Importing this module has no filesystem side effects. POSIX worker commands use
separate sessions: cancel via the marker and allow cleanup before force-stopping
the worker. Killing just the worker's group cannot kill a tool's separate group.
"""

from contextlib import contextmanager
from contextvars import ContextVar
import itertools
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import time


_cancel_file = None
_tools = {}
_scoped_tools = ContextVar("dj_sync_tools", default={})
_scoped_cancel = ContextVar("dj_sync_cancel", default=None)
_POLL_SECONDS = 0.1
_SUPPORTED_TOOLS = {"ffmpeg", "ffprobe", "yt-dlp", "sockseek", "fpcalc"}


def app_data_dir(home=None, platform=None, environ=None):
    """Return a platform-native Path without creating it."""
    home = Path.home() if home is None else Path(home)
    platform = sys.platform if platform is None else platform
    environ = os.environ if environ is None else environ
    if platform == "darwin":
        return home / "Library" / "Application Support" / "Soulseek DJ Sync"
    if platform == "win32":
        base = environ.get("LOCALAPPDATA") or environ.get("APPDATA")
        return (Path(base) if base else home / "AppData" / "Local") / "Soulseek DJ Sync"
    base = Path(environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    if not base.is_absolute():
        base = home / ".local" / "share"
    return base / "soulseek-dj-sync"


def reports_dir(project_dir, data_dir):
    """Choose a user report location without creating files during import."""
    legacy = Path(project_dir) / "DJ Sync Reports"
    return legacy if legacy.is_dir() and os.access(legacy, os.W_OK) else Path(data_dir) / 'Reports'


def find_executable(name, explicit=None, home=None, platform=None):
    """Find a supported tool, returning its path as str or raising RuntimeError.

    Explicit paths never silently fall back. Discovery checks PATH then a small
    set of bin/Downloads locations; it never searches recursively.
    """
    if name not in _SUPPORTED_TOOLS:
        raise ValueError("Unsupported tool: " + str(name))
    home = Path.home() if home is None else Path(home)
    platform = sys.platform if platform is None else platform
    windows = platform == "win32"

    def valid(path):
        return path.is_file() and (path.suffix.lower() == ".exe" if windows
                                  else os.access(path, os.X_OK))

    if explicit is not None:
        path = Path(explicit).expanduser()
        if valid(path):
            return str(path)
        raise RuntimeError(f"Invalid {name} executable: {path} (expected an executable file)")
    executable = name + (".exe" if windows else "")
    found = shutil.which(executable)
    if found and valid(Path(found)):
        return str(found)
    program = Path(__file__).resolve().parent
    directories = [program / "bin", program, home / "bin", home / ".local" / "bin"]
    if platform == "darwin":
        directories += [Path("/opt/homebrew/bin"), Path("/usr/local/bin")]
    elif not windows:
        directories += [Path("/usr/local/bin"), Path("/usr/bin")]
    candidates = [folder / executable for folder in directories]
    if name == "sockseek":
        downloads = home / "Downloads"
        if platform == "darwin":
            candidates.insert(0, downloads / "sockseek_3.0.6_osx-arm64" / "sockseek")
        candidates += [downloads / executable, downloads / "sockseek" / executable]
        candidates += [folder / executable for folder in
                       itertools.islice(downloads.glob("sockseek_*"), 64)]
    for candidate in candidates:
        if valid(candidate):
            return str(candidate)
    raise RuntimeError(f"Missing tool: {name}. Install it on PATH or provide an explicit executable path.")


def configure(cancel_file=None, tools=None):
    """Replace process-local settings; configure() resets both to CLI defaults.

    tools maps exact argv[0] names to explicit executable paths. Values are used
    verbatim; callers can validate them with find_executable(..., explicit=...).
    """
    global _cancel_file, _tools
    _cancel_file = None if cancel_file is None else Path(cancel_file)
    _tools = {} if tools is None else dict(tools)


@contextmanager
def use_tools(tools):
    token = _scoped_tools.set(tools)
    try:
        yield
    finally:
        _scoped_tools.reset(token)


@contextmanager
def use_cancellation(check):
    token = _scoped_cancel.set(check)
    try:
        yield
    finally:
        _scoped_cancel.reset(token)


def check_cancelled():
    """Raise KeyboardInterrupt if the configured cancellation marker exists."""
    check = _scoped_cancel.get()
    if (check and check()) or (_cancel_file is not None and _cancel_file.exists()):
        raise KeyboardInterrupt("DJ Sync cancelled")


def cancellable_sleep(delay):
    """Sleep normally in CLI mode, polling the marker in configured workers."""
    if _cancel_file is None:
        return time.sleep(delay)
    if delay < 0:
        raise ValueError("sleep length must be non-negative")
    deadline = time.monotonic() + delay
    while True:
        check_cancelled()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(_POLL_SECONDS, remaining))


def stop_process_tree(process):
    """Force-stop an owned Popen tree and reap its leader, with bounded waits.

    POSIX uses a group only when it is the child's own group, never the caller's.
    Start GUI workers with start_new_session=True for group cleanup. Ordinary
    non-group-leader Popen objects get direct-child termination only on POSIX.
    Descendants that deliberately detach are outside this ownership contract.
    """
    if process.pid == os.getpid():
        raise ValueError("Refusing to stop the current process")
    if sys.platform == "win32":
        if process.poll() is None:
            try:
                subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=3, check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass
            if process.poll() is None:
                process.kill()
    else:
        group = getattr(process, "_dj_sync_process_group", None)
        if group is None and process.poll() is None:
            try:
                if os.getpgid(process.pid) == process.pid:
                    group = process.pid
            except ProcessLookupError:
                pass
        try:
            if group == process.pid and group != os.getpgrp():
                os.killpg(group, signal.SIGKILL)
                # Repeated cleanup must not signal a subsequently reused group.
                process._dj_sync_process_group = None
            elif process.poll() is None:
                process.kill()
        except ProcessLookupError:
            process._dj_sync_process_group = None
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)


def run_command(args, **kwargs):
    """subprocess.run-compatible common options, plus marker cancellation.

    With no marker configured this delegates directly to subprocess.run, keeping
    existing monkeypatches and subprocess semantics intact. Configured mode owns
    a POSIX session and supports input, capture_output, text/encoding, streams,
    check, timeout, and normal Popen keywords (but not a custom process group).
    POSIX TimeoutExpired output/stderr remain bytes, as with subprocess.run;
    Windows collects the final output after termination, as subprocess.run does.
    """
    if not isinstance(args, (str, bytes, os.PathLike)) and args:
        name = os.fspath(args[0])
        replacement = _scoped_tools.get().get(name) or _tools.get(name)
        if replacement is None and name in _SUPPORTED_TOOLS and shutil.which(name) is None:
            replacement = find_executable(name)
        if replacement is not None:
            args = [os.fspath(replacement), *args[1:]]
    if _cancel_file is None and _scoped_cancel.get() is None:
        return subprocess.run(args, **kwargs)
    check_cancelled()
    timeout = kwargs.pop("timeout", None)
    check = kwargs.pop("check", False)
    input_data = kwargs.pop("input", None)
    if input_data is not None:
        if kwargs.get("stdin") is not None:
            raise ValueError("stdin and input arguments may not both be used.")
        kwargs["stdin"] = subprocess.PIPE
    if kwargs.pop("capture_output", False):
        if kwargs.get("stdout") is not None or kwargs.get("stderr") is not None:
            raise ValueError("stdout and stderr arguments may not be used with capture_output.")
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    if os.name == "posix":
        if kwargs.get("process_group") is not None:
            raise ValueError("Custom process_group is incompatible with runtime ownership")
        kwargs["start_new_session"] = True
    deadline = None if timeout is None else time.monotonic() + timeout
    with subprocess.Popen(args, **kwargs) as process:
        if os.name == "posix":
            process._dj_sync_process_group = process.pid
        partial = None
        try:
            while True:
                check_cancelled()
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    raise subprocess.TimeoutExpired(args, timeout,
                                                    output=None if partial is None else partial.output,
                                                    stderr=None if partial is None else partial.stderr)
                try:
                    stdout, stderr = process.communicate(input=input_data, timeout=(
                        _POLL_SECONDS if remaining is None else min(_POLL_SECONDS, remaining)))
                    check_cancelled()
                    break
                except subprocess.TimeoutExpired as exc:
                    partial = exc
                    input_data = None
        except BaseException as exc:
            stop_process_tree(process)
            # Bounded drainage: an independently detached descendant may still
            # hold an inherited pipe open, so never communicate indefinitely.
            try:
                stdout, stderr = process.communicate(timeout=0.2)
                if sys.platform == "win32" and isinstance(exc, subprocess.TimeoutExpired):
                    exc.stdout, exc.stderr = stdout, stderr
            except subprocess.TimeoutExpired:
                pass
            raise
        result = subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
        if check:
            result.check_returncode()
        return result


def open_folder(path):
    """Open a folder in the native file manager without a shell (10s limit)."""
    path = os.fspath(path)
    if sys.platform == "win32":
        os.startfile(path)
        return None
    command = "open" if sys.platform == "darwin" else "xdg-open"
    return subprocess.run([command, path], check=True, timeout=10)


def move_to_trash(path):
    """Use the native macOS Trash and return the actual resulting location."""
    if sys.platform != 'darwin':
        raise RuntimeError('Moving library files to Trash requires macOS.')
    path = os.path.abspath(path)
    # Finish the native operation even if cancellation arrives during it.
    result = subprocess.run(['/usr/bin/trash', '-s', '-v', path], text=True,
                            capture_output=True, timeout=30)
    if result.returncode:
        raise OSError(result.stderr.strip() or 'macOS could not move the file to Trash.')
    # Native trash writes its verbose move record to stderr on macOS.
    prefix = f'# Moved "{path}" to "'
    output = (result.stderr or result.stdout).removesuffix('\n')
    if output.startswith(prefix) and output.endswith('"'):
        return output[len(prefix):-1]
    raise OSError('macOS Trash did not return the resulting location.')
