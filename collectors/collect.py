#!/usr/bin/env python3
"""
AgentBoard session data collector.

PRIVACY: This script ONLY extracts aggregate numeric stats from Claude Code
transcripts. It NEVER reads, stores, or transmits any conversation content,
code, prompts, or responses.

Called by hook.sh with arguments:
  1. session_id
  2. transcript_path
  3. cwd (optional — project directory)
"""

import ast
import glob
import hashlib
import json
import os
import platform as platform_module
import re
import socket
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import datetime

MAX_MINS_PER_DAY = 960
MAX_MINS_PER_SESSION = 480
HUMAN_TOKENS_PER_MIN = 300
CLAUDE_IDLE_GAP_SECS = 10 * 60
SESSION_TAIL_SECS = 2 * 60
SYNC_INTERVAL_SECS = 180
INVENTORY_CACHE_TTL_SECS = 300
AGENTBOARD_SCRIPT_RELEASE = "2026-12-02:reasoning.1"
__version__ = AGENTBOARD_SCRIPT_RELEASE
REPARSE_ON_UPGRADE_RELEASES = {"2026-05-14", "2026-08-31"}
COMMON_CA_BUNDLE_PATHS = (
    "/etc/ssl/cert.pem",
    "/private/etc/ssl/cert.pem",
    "/etc/ssl/certs/ca-certificates.crt",
    "/opt/homebrew/etc/openssl@3/cert.pem",
    "/usr/local/etc/openssl@3/cert.pem",
)


def build_ssl_context():
    candidates = []
    env_bundle = os.environ.get("SSL_CERT_FILE")
    if env_bundle:
        candidates.append(env_bundle)

    try:
        import certifi  # type: ignore

        candidates.append(certifi.where())
    except Exception:
        pass

    try:
        defaults = ssl.get_default_verify_paths()
        candidates.extend([defaults.cafile, defaults.openssl_cafile])
    except Exception:
        pass

    candidates.extend(COMMON_CA_BUNDLE_PATHS)
    seen = set()
    for candidate in candidates:
        if not candidate or candidate in seen or not os.path.exists(candidate):
            continue
        seen.add(candidate)
        try:
            return ssl.create_default_context(cafile=candidate)
        except Exception:
            continue

    return ssl.create_default_context()


def sanitize_host_id(value):
    sanitized = re.sub(r"[^A-Za-z0-9_.-]+", "_", (value or "").strip()).strip("._")
    return sanitized[:80] or "unknown"


def detect_device_name():
    env_value = os.environ.get("AGENTBOARD_DEVICE_NAME", "").strip()
    if env_value:
        return env_value
    try:
        hostname = socket.gethostname().strip()
        if hostname:
            return hostname
    except Exception:
        pass
    return ""


def get_host_id():
    return sanitize_host_id(os.environ.get("AGENTBOARD_HOST_ID", "") or detect_device_name())


def normalize_device_platform(value):
    normalized = (value or "").strip().lower()
    if not normalized:
        return ""
    if normalized.startswith("darwin") or normalized in ("mac", "macos", "mac os", "mac os x"):
        return "macos"
    if normalized.startswith("win") or "windows" in normalized:
        return "win32"
    if normalized.startswith("linux") or "linux" in normalized:
        return "linux"
    return normalized


def detect_platform_name():
    env_value = os.environ.get("AGENTBOARD_PLATFORM", "").strip()
    if env_value:
        return normalize_device_platform(env_value)
    try:
        return normalize_device_platform(platform_module.system())
    except Exception:
        return ""


SSL_CONTEXT = build_ssl_context()
AGENTBOARD_DIR = os.path.expanduser("~/.agentboard")
HOST_ID = get_host_id()
LOG_DIR = os.path.join(AGENTBOARD_DIR, "logs")
SYNC_LOG_PATH = os.path.join(LOG_DIR, "claude-sync.log")
LAST_SUCCESS_PATH = os.path.join(LOG_DIR, "claude-last-success.txt")
SYNC_LOCK_PATH = os.path.join(AGENTBOARD_DIR, f"claude-sync.{HOST_ID}.lock")
MAX_LOG_BYTES = 10 * 1024 * 1024


def rotate_log(path):
    try:
        if not os.path.exists(path) or os.path.getsize(path) < MAX_LOG_BYTES:
            return
        backup_one = path + ".1"
        backup_two = path + ".2"
        if os.path.exists(backup_two):
            os.remove(backup_two)
        if os.path.exists(backup_one):
            os.replace(backup_one, backup_two)
        os.replace(path, backup_one)
    except Exception:
        pass


def log_sync(message):
    line = f"[agentboard-claude] {message}"
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        rotate_log(SYNC_LOG_PATH)
        with open(SYNC_LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    if sys.stderr.isatty():
        print(line, file=sys.stderr)


def log_sync_error(context, error):
    detail = str(error)
    if isinstance(error, urllib.error.HTTPError):
        try:
            body = error.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        detail = f"HTTP {error.code}: {error.reason}"
        if body:
            detail += f" body={body}"
    log_sync(f"{context}: {detail}")


def mark_last_success():
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        with open(LAST_SUCCESS_PATH, "w", encoding="utf-8") as f:
            f.write(datetime.now().astimezone().isoformat() + "\n")
    except Exception:
        pass


def emit_json(payload):
    try:
        print(json.dumps(payload))
    except BrokenPipeError:
        try:
            sys.stdout.close()
        except Exception:
            pass


def clamp_minutes(active_seconds, max_minutes):
    if active_seconds <= 0:
        return 0
    return min(max_minutes, int(round(active_seconds / 60.0)))


def build_engaged_windows(events, gap_cap_secs, tail_secs):
    if not events:
        return []

    windows = []
    sorted_events = sorted(events, key=lambda e: e[1])
    for index, (_, ts) in enumerate(sorted_events):
        start = ts.timestamp()
        if index + 1 < len(sorted_events):
            next_start = sorted_events[index + 1][1].timestamp()
            end = min(start + gap_cap_secs, next_start)
        else:
            end = start + tail_secs
        if end > start:
            windows.append((start, end))

    if not windows:
        return []

    merged = [list(windows[0])]
    for start, end in windows[1:]:
        last = merged[-1]
        if start <= last[1]:
            last[1] = max(last[1], end)
        else:
            merged.append([start, end])

    return merged


def estimate_engaged_seconds(events, gap_cap_secs, tail_secs):
    """Estimate engaged time from event gaps with an idle cap."""
    windows = build_engaged_windows(events, gap_cap_secs, tail_secs)
    return int(sum(end - start for start, end in windows))


def windows_to_payload(windows):
    return [
        {
            "start_at": datetime.fromtimestamp(start).astimezone().isoformat(),
            "end_at": datetime.fromtimestamp(end).astimezone().isoformat(),
        }
        for start, end in windows
    ]


def build_tool_breakdown(tool_counts, top_n=4):
    total_calls = sum(tool_counts.values())
    if total_calls <= 0:
        return []

    ordered = sorted(
        tool_counts.items(),
        key=lambda item: (-item[1], item[0].lower()),
    )[:top_n]
    return [
        {
            "tool": tool,
            "count": count,
            "percentage": int(round((count / total_calls) * 100)),
        }
        for tool, count in ordered
    ]


def make_day_bucket():
    return {
        "events": [],
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_read_tokens": 0,
        "cache_creation_tokens": 0,
        "user_msgs": 0,
        "assistant_msgs": 0,
        "lines_added": 0,
        "lines_removed": 0,
        "projects": set(),
        "tool_calls": 0,
        "tool_counts": defaultdict(int),
        "files_touched": set(),
    }


SHELL_HEREDOC_START_RE = re.compile(
    r"(?m)^(?P<command_line>.*?<<(?P<strip_tabs>-?)[ \t]*"
    r"(?P<quote>['\"]?)(?P<delimiter>[A-Za-z_][A-Za-z0-9_]*)"
    r"(?P=quote)[^\r\n]*)\r?$"
)
SHELL_CAT_COMMAND_RE = re.compile(r"(?:^|[;&|]\s*)cat(?:\s|$)", re.IGNORECASE)
SHELL_PYTHON_COMMAND_RE = re.compile(
    r"(?:^|[;&|]\s*)python(?:3(?:\.\d+)?)?(?:\s|$)", re.IGNORECASE
)
SHELL_PIPE_RE = re.compile(r"(?<!\|)\|(?!\|)")
SHELL_OUTPUT_REDIRECT_RE = re.compile(
    r"(?:^|[ \t])(?P<operator>>>?)(?![>&])[ \t]*"
    r"(?P<target>\"[^\"\r\n]+\"|'[^'\r\n]+'|[^\s;&|<>]+)"
)


def count_text_lines(value):
    return len(value.splitlines()) if isinstance(value, str) and value else 0


def iter_shell_heredocs(command):
    """Yield shell heredoc command lines and bodies without executing the command."""
    if not isinstance(command, str) or not command:
        return

    cursor = 0
    while True:
        start_match = SHELL_HEREDOC_START_RE.search(command, cursor)
        if not start_match:
            return

        body_start = start_match.end()
        if command.startswith("\r\n", body_start):
            body_start += 2
        elif command.startswith("\n", body_start):
            body_start += 1
        else:
            cursor = start_match.end()
            continue

        delimiter = start_match.group("delimiter")
        delimiter_prefix = r"\t*" if start_match.group("strip_tabs") else ""
        end_match = re.search(
            rf"(?m)^{delimiter_prefix}{re.escape(delimiter)}[ \t]*\r?$",
            command[body_start:],
        )
        if not end_match:
            cursor = body_start
            continue

        body_end = body_start + end_match.start()
        yield start_match.group("command_line"), command[body_start:body_end]
        cursor = body_start + end_match.end()


def extract_shell_output_target(command_line):
    """Return a static shell redirection target, or an empty string if unknown."""
    if not isinstance(command_line, str):
        return ""

    for match in SHELL_OUTPUT_REDIRECT_RE.finditer(command_line):
        target = match.group("target").strip()
        if len(target) >= 2 and target[0] == target[-1] and target[0] in {'"', "'"}:
            target = target[1:-1]
        if (
            target
            and target not in {"-", "/dev/null"}
            and "$" not in target
            and "`" not in target
        ):
            return target
    return ""


def is_literal_shell_heredoc(command_line):
    match = SHELL_HEREDOC_START_RE.search(command_line or "")
    return bool(match and match.group("quote"))


def resolve_static_python_string(node, constants, seen=None):
    """Resolve only inert Python string expressions; never evaluate code."""
    seen = set(seen or ())
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in seen:
            return None
        seen.add(node.id)
        return constants.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = resolve_static_python_string(node.left, constants, seen)
        right = resolve_static_python_string(node.right, constants, seen)
        if left is not None and right is not None:
            return left + right
    if isinstance(node, ast.JoinedStr):
        parts = []
        for value in node.values:
            if not isinstance(value, ast.Constant) or not isinstance(value.value, str):
                return None
            parts.append(value.value)
        return "".join(parts)
    return None


def collect_static_python_strings(tree):
    assignments = defaultdict(list)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments[target.id].append(node.value)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            assignments[node.target.id].append(node.value)

    constants = {}
    unresolved = {
        name: values[0] for name, values in assignments.items() if len(values) == 1
    }
    for _ in range(len(unresolved) + 1):
        progressed = False
        for name, value in list(unresolved.items()):
            resolved = resolve_static_python_string(value, constants, {name})
            if resolved is None:
                continue
            constants[name] = resolved
            del unresolved[name]
            progressed = True
        if not progressed:
            break
    return constants


def is_python_open_call(node):
    return (
        isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "open")
            or (
                isinstance(node.func, ast.Attribute)
                and node.func.attr == "open"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "io"
            )
        )
    )


def collect_python_file_handles(tree):
    """Return names statically bound to the built-in open() result."""
    handles = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            value = node.value
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if is_python_open_call(value):
                handles.update(
                    target.id for target in targets if isinstance(target, ast.Name)
                )
        elif isinstance(node, ast.With):
            for item in node.items:
                if is_python_open_call(item.context_expr) and isinstance(
                    item.optional_vars, ast.Name
                ):
                    handles.add(item.optional_vars.id)
    return handles


def is_python_file_write_call(call, file_handles):
    """Recognize only common writes whose receiver is statically file-backed."""
    if not isinstance(call, ast.Call) or not isinstance(call.func, ast.Attribute):
        return False
    if call.func.attr in {"write_text", "write_bytes"}:
        return True
    if call.func.attr not in {"write", "writelines"}:
        return False

    receiver = call.func.value
    return is_python_open_call(receiver) or (
        isinstance(receiver, ast.Name) and receiver.id in file_handles
    )


def assigned_names_containing(tree, target_node):
    """Find direct assignment targets whose value contains target_node."""
    names = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Assign, ast.AnnAssign)):
            continue
        if target_node not in ast.walk(node.value):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        names.update(target.id for target in targets if isinstance(target, ast.Name))
    return names


def extract_python_literal_line_changes(source):
    """Count literal file edits in a Python heredoc without running the script."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, TypeError):
        return 0, 0

    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    file_handles = collect_python_file_handles(tree)
    file_writes = [
        call for call in calls if is_python_file_write_call(call, file_handles)
    ]
    if not file_writes:
        return 0, 0

    constants = collect_static_python_strings(tree)
    written_names = {
        node.id
        for call in file_writes
        for arg in call.args
        for node in ast.walk(arg)
        if isinstance(node, ast.Name)
    }
    written_node_ids = {
        id(node)
        for call in file_writes
        for arg in call.args
        for node in ast.walk(arg)
    }
    lines_added = 0
    lines_removed = 0
    for call in calls:
        if not isinstance(call.func, ast.Attribute):
            continue
        if call.func.attr == "replace" and len(call.args) >= 2:
            assigned_names = assigned_names_containing(tree, call)
            if id(call) not in written_node_ids and not (
                assigned_names & written_names
            ):
                continue
            old = resolve_static_python_string(call.args[0], constants)
            new = resolve_static_python_string(call.args[1], constants)
            if old is not None and new is not None:
                lines_removed += count_text_lines(old)
                lines_added += count_text_lines(new)
        elif (
            call in file_writes
            and call.func.attr in {"write", "write_text"}
            and call.args
        ):
            content = resolve_static_python_string(call.args[0], constants)
            if content is not None:
                lines_added += count_text_lines(content)
    return lines_added, lines_removed


def extract_bash_line_changes(command):
    """Recover deterministic line changes from common Claude Bash write patterns."""
    lines_added = 0
    lines_removed = 0
    files_touched = set()

    for command_line, body in iter_shell_heredocs(command) or ():
        if not is_literal_shell_heredoc(command_line):
            continue
        if SHELL_CAT_COMMAND_RE.search(command_line):
            if SHELL_PIPE_RE.search(command_line):
                continue
            target = extract_shell_output_target(command_line)
            lines_added += count_text_lines(body)
            if target:
                files_touched.add(target)
        elif SHELL_PYTHON_COMMAND_RE.search(command_line):
            added, removed = extract_python_literal_line_changes(body)
            lines_added += added
            lines_removed += removed

    return lines_added, lines_removed, files_touched


def iter_tool_use_blocks(message):
    if not isinstance(message, dict):
        return
    content = message.get("content")
    if not isinstance(content, list):
        return
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_use":
            yield block


def iter_assistant_messages(entry):
    if not isinstance(entry, dict):
        return

    msg_type = entry.get("type", "")
    if msg_type == "assistant":
        message = entry.get("message")
        if isinstance(message, dict):
            yield message

    data = entry.get("data")
    if not isinstance(data, dict):
        return

    for key in ("message", "assistant_message"):
        candidate = data.get(key)
        if isinstance(candidate, dict):
            yield candidate

    candidates = data.get("messages")
    if isinstance(candidates, list):
        for candidate in candidates:
            if isinstance(candidate, dict):
                yield candidate


def should_skip_message(message, seen_msg_ids):
    if seen_msg_ids is None or not isinstance(message, dict):
        return False

    message_id = message.get("id")
    if not message_id:
        return False

    if message_id in seen_msg_ids:
        return True

    seen_msg_ids.add(message_id)
    return False


def tool_use_dedupe_key(message, block):
    block_id = block.get("id") if isinstance(block, dict) else None
    if block_id:
        return f"id:{block_id}"

    message_id = message.get("id") if isinstance(message, dict) else ""
    try:
        input_key = json.dumps(
            block.get("input", {}) if isinstance(block, dict) else {},
            sort_keys=True,
            separators=(",", ":"),
        )
    except Exception:
        input_key = str(block.get("input", {}) if isinstance(block, dict) else {})
    return f"fallback:{message_id}:{block.get('name', '')}:{input_key}"


def should_skip_tool_use(message, block, seen_tool_use_ids):
    if seen_tool_use_ids is None:
        return False

    key = tool_use_dedupe_key(message, block)
    if key in seen_tool_use_ids:
        return True

    seen_tool_use_ids.add(key)
    return False


def accumulate_day_stats(
    day,
    project_dir,
    ts,
    entry,
    seen_msg_ids=None,
    seen_tool_use_ids=None,
):
    msg_type = entry.get("type", "")

    if msg_type == "user":
        day["events"].append(("user_message", ts))
        day["user_msgs"] += 1
        if project_dir:
            day["projects"].add(project_dir)
        return

    if msg_type == "progress":
        day["events"].append(("progress_activity", ts))

    for message in iter_assistant_messages(entry):
        if not should_skip_message(message, seen_msg_ids):
            day["events"].append(("assistant_message", ts))
            day["assistant_msgs"] += 1

            usage = message.get("usage", {}) if isinstance(message, dict) else {}
            day["input_tokens"] += usage.get("input_tokens", 0)
            day["output_tokens"] += usage.get("output_tokens", 0)
            day["cache_read_tokens"] += usage.get("cache_read_input_tokens", 0)
            day["cache_creation_tokens"] += usage.get("cache_creation_input_tokens", 0)

        for block in iter_tool_use_blocks(message):
            if should_skip_tool_use(message, block, seen_tool_use_ids):
                continue

            name = block.get("name", "")
            inp = block.get("input", {})
            day["events"].append(("tool_call", ts))
            day["tool_calls"] += 1
            if name:
                day["tool_counts"][name] += 1

            file_path = inp.get("file_path", "")
            if file_path:
                day["files_touched"].add(file_path)

            if name == "Edit":
                old = inp.get("old_string", "")
                new = inp.get("new_string", "")
                day["lines_removed"] += len(old.splitlines()) if old else 0
                day["lines_added"] += len(new.splitlines()) if new else 0
            elif name == "Write":
                content = inp.get("content", "")
                day["lines_added"] += len(content.splitlines()) if content else 0
            elif name == "Bash":
                added, removed, bash_files = extract_bash_line_changes(
                    inp.get("command", "")
                )
                day["lines_added"] += added
                day["lines_removed"] += removed
                day["files_touched"].update(bash_files)


def build_stats_from_day(data, max_minutes):
    events = sorted(data["events"], key=lambda item: item[1])
    if not events:
        return None

    windows = build_engaged_windows(events, CLAUDE_IDLE_GAP_SECS, SESSION_TAIL_SECS)
    active_seconds = int(sum(end - start for start, end in windows))
    coding_time_mins = clamp_minutes(active_seconds, max_minutes)
    ai_time_mins = (
        max(1, int(data["output_tokens"] / HUMAN_TOKENS_PER_MIN))
        if data["output_tokens"] > 0
        else 0
    )

    return {
        "reasoning_version": "claude-reasoning.1",
        "reasoning_tokens": None,
        "reasoning_status": "not_reported",
        "reasoning_event_count": 0,
        "reasoning_output_tokens": None,
        "coding_time_mins": coding_time_mins,
        "ai_time_mins": ai_time_mins,
        "tokens_used": data["input_tokens"] + data["output_tokens"],
        "provider_total_tokens": data["input_tokens"]
        + data["output_tokens"]
        + data["cache_read_tokens"]
        + data["cache_creation_tokens"],
        "input_tokens": data["input_tokens"],
        "output_tokens": data["output_tokens"],
        "cache_read_tokens": data["cache_read_tokens"],
        "cache_creation_tokens": data["cache_creation_tokens"],
        "lines_changed": data["lines_added"] - data["lines_removed"],
        "lines_added": data["lines_added"],
        "lines_removed": data["lines_removed"],
        "messages": data["user_msgs"] + data["assistant_msgs"],
        "assistant_messages": data["assistant_msgs"],
        "projects": len(data["projects"]),
        "tool_calls": data["tool_calls"],
        "tool_breakdown": build_tool_breakdown(data["tool_counts"]),
        "files_touched": len(data["files_touched"]),
        "first_event_at": events[0][1].isoformat(),
        "last_event_at": events[-1][1].isoformat(),
        "engaged_windows": windows_to_payload(windows),
    }



def require_reasoning_ack(payload, response):
    version = payload.get("reasoning_version")
    if version and (not isinstance(response, dict) or response.get("reasoning_version") != version
                    or "checkin" not in response or response.get("skipped")):
        raise RuntimeError("Server has not acknowledged reasoning coverage; update server before collector and retry")
    return response


def post_checkin(api, payload):
    req = urllib.request.Request(
        api,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "AgentBoard-CLI/1.0"},
        method="POST",
    )
    try:
        response = urllib.request.urlopen(req, timeout=10, context=SSL_CONTEXT)
        body = response.read().decode("utf-8", errors="replace")
        parsed = json.loads(body) if body else {}
        return require_reasoning_ack(payload, parsed if isinstance(parsed, dict) else {})
    except urllib.error.HTTPError as error:
        body = ""
        try:
            body = error.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        message = f"HTTP {error.code}: {error.reason}"
        if body:
            message += f" body={body}"
        raise RuntimeError(message) from error


def recover_token_from_claim(config_path, config):
    claim_code = config.get("claim_code", "")
    api = config.get("api", "")
    if not claim_code or not api:
        return config

    api_base = api.replace("/api/checkin", "")
    try:
        req = urllib.request.Request(
            f"{api_base}/api/claim/{claim_code}/status",
            headers={"User-Agent": "AgentBoard-CLI/1.0"},
        )
        response = urllib.request.urlopen(req, timeout=5, context=SSL_CONTEXT)
        data = json.loads(response.read().decode("utf-8"))
    except Exception:
        return config

    token = data.get("token", "") if data.get("status") == "claimed" else ""
    if not token:
        return config

    config["token"] = token
    try:
        with open(config_path, "w", encoding="utf-8") as f:
            json.dump(config, f, indent=2)
    except Exception:
        pass
    return config


def load_config():
    config_path = os.path.join(AGENTBOARD_DIR, "config.json")
    try:
        with open(config_path, encoding="utf-8") as f:
            config = json.load(f)
    except Exception:
        return None

    api = config.get("api", "")
    if not api:
        return None

    token = config.get("token", "")
    if not token:
        config = recover_token_from_claim(config_path, config)
        token = config.get("token", "")
    if not token:
        return None

    return {
        "token": token,
        "api": api,
        "device_name": config.get("device_name") or detect_device_name(),
        "platform": config.get("platform") or detect_platform_name(),
        "logs_dir": config.get("logs_dir", LOG_DIR),
    }


def namespaced_session_id(session_id):
    if session_id.startswith("claude:"):
        return session_id
    return f"claude:{session_id}"


def post_cached_session(config, payload, send):
    """Deduplicate acknowledged session/day payloads across hook and daemon.

    Persist hashes and acknowledgment status, never tokens or session metrics. Holding the lock
    through the request prevents two processes from sending the same snapshot.
    Full rescans bypass the cache; failures and server debounce remain retryable.
    """
    source = payload.get("source", "claude_code")
    cache_path = os.path.join(AGENTBOARD_DIR, f"upload-cache.{source}.{HOST_ID}.json")
    os.makedirs(AGENTBOARD_DIR, exist_ok=True)
    with open(cache_path + ".lock", "a", encoding="utf-8") as lock:
        try:
            import fcntl
        except ImportError:
            # Without cross-process locking, preserve uploads rather than risk
            # losing cache updates. The existing file-signature cache still works.
            return send(payload)
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            with open(cache_path, encoding="utf-8") as f:
                cached = json.load(f)
            if not isinstance(cached, dict):
                cached = {}
        except (OSError, ValueError):
            cached = {}

        identity = [
            config["api"], config["token"], payload.get("device_name", ""),
            payload.get("platform", ""), payload["session_id"], payload["date"],
        ]
        key = hashlib.sha256(json.dumps(identity).encode("utf-8")).hexdigest()
        digest = hashlib.sha256(json.dumps(
            dict(payload, full_rescan=False), sort_keys=True, separators=(",", ":")
        ).encode("utf-8")).hexdigest()
        previous = cached.get(key)
        if (
            not payload.get("full_rescan")
            and isinstance(previous, dict)
            and previous.get("digest") == digest
        ):
            return {
                "ok": True, "skipped": "unchanged_payload",
                "shadow_status": previous.get("shadow_status"),
                "reasoning_version": payload.get("reasoning_version"),
            }

        response = require_reasoning_ack(payload, send(payload))
        # A successful HTTP status can mean that V1 was debounced, or that the
        # V2 write is unsupported. Neither acknowledges the entire snapshot.
        if (
            not isinstance(response, dict)
            or "checkin" not in response
            or response.get("skipped")
        ):
            return response
        if payload.get("measurement_version") and response.get("shadow_status") not in (
            "accepted", "already_current", "rejected_older_revision"
        ):
            return response
        cached[key] = {"digest": digest, "shadow_status": response.get("shadow_status")}
        # Bound the optimization cache. Eviction only causes an extra upload.
        while len(cached) > 10000:
            del cached[next(iter(cached))]
        temporary_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=AGENTBOARD_DIR,
                prefix=".upload-cache-", delete=False,
            ) as f:
                temporary_path = f.name
                json.dump(cached, f, sort_keys=True)
            os.replace(temporary_path, cache_path)
        except OSError as error:
            log_sync(f"failed to save upload cache: {error}")
        finally:
            if temporary_path and os.path.exists(temporary_path):
                os.unlink(temporary_path)
        return response


def post_session(
    config, session_id, date_str, stats, full_rescan=False
):
    return post_cached_session(
        config,
        {
            "token": config["token"],
            "device_name": config.get("device_name", ""),
            "platform": config.get("platform", ""),
            "session_id": namespaced_session_id(session_id),
            "date": date_str,
            "coding_time_mins": stats["coding_time_mins"],
            "ai_time_mins": stats["ai_time_mins"],
            "tokens_used": stats["tokens_used"],
            "provider_total_tokens": stats["provider_total_tokens"],
            "input_tokens": stats["input_tokens"],
            "output_tokens": stats["output_tokens"],
            "cache_read_tokens": stats["cache_read_tokens"],
            "cache_creation_tokens": stats["cache_creation_tokens"],
            "thoughts_tokens": 0,
            "reasoning_version": "claude-reasoning.1",
            "reasoning_tokens": None,
            "reasoning_status": "not_reported",
            "reasoning_event_count": 0,
            "reasoning_output_tokens": None,
            "tool_tokens": 0,
            "lines_changed": stats["lines_changed"],
            "lines_added": stats["lines_added"],
            "lines_removed": stats["lines_removed"],
            "sessions": 1,
            "messages": stats["messages"],
            "assistant_messages": stats["assistant_messages"],
            "projects": stats["projects"],
            "tool_calls": stats["tool_calls"],
            "tool_breakdown": stats.get("tool_breakdown", []),
            "collector_version": __version__,
            "full_rescan": full_rescan,
            "files_touched": stats["files_touched"],
            "first_event_at": stats["first_event_at"],
            "last_event_at": stats["last_event_at"],
            "engaged_windows": stats["engaged_windows"],
        },
        lambda payload: post_checkin(config["api"], payload),
    )


def post_inventory(config, session_ids, full_rescan=False):
    post_checkin(
        config["api"],
        {
            "token": config["token"],
            "device_name": config.get("device_name", ""),
            "platform": config.get("platform", ""),
            "mode": "inventory",
            "source": "claude_code",
            "session_ids": sorted(
                {namespaced_session_id(session_id) for session_id in session_ids if session_id}
            ),
            "collector_version": __version__,
            "full_rescan": full_rescan,
        },
    )


def default_claude_project_roots():
    roots = []
    claude_config_dir = os.environ.get("CLAUDE_CONFIG_DIR", "")
    if claude_config_dir:
        roots.append(os.path.join(claude_config_dir, "projects"))
    roots.append(os.path.expanduser("~/.claude/projects"))
    return roots


def resolve_transcript_roots(root_dir=""):
    candidates = [root_dir] if root_dir else default_claude_project_roots()
    roots = []
    seen = set()
    for candidate in candidates:
        if not candidate:
            continue
        normalized = os.path.abspath(os.path.expanduser(candidate))
        if not os.path.isdir(normalized):
            continue
        real = os.path.realpath(normalized)
        if real in seen:
            continue
        seen.add(real)
        roots.append(normalized)
    return roots


def infer_project_dir(transcript_path, root_dir=""):
    proj_dir = os.path.dirname(transcript_path)
    for root in resolve_transcript_roots(root_dir):
        prefix = os.path.join(root, "")
        if proj_dir.startswith(prefix):
            return proj_dir[len(prefix):].lstrip("-").replace("-", "/")
    return ""


def infer_project_root(transcript_path, root_dir=""):
    proj_dir = os.path.dirname(transcript_path)
    for root in resolve_transcript_roots(root_dir):
        prefix = os.path.join(root, "")
        if not proj_dir.startswith(prefix):
            continue

        encoded = proj_dir[len(prefix):].lstrip("-")
        if not encoded:
            continue

        candidate = os.path.sep + encoded.replace("-", os.path.sep)
        if os.path.isdir(candidate):
            return candidate
    return ""


def iter_transcript_files(root_dir=""):
    seen = set()
    for root in resolve_transcript_roots(root_dir):
        pattern = os.path.join(root, "**", "*.jsonl")
        for path in glob.glob(pattern, recursive=True):
            if not os.path.isfile(path):
                continue
            real = os.path.realpath(path)
            if real in seen:
                continue
            seen.add(real)
            yield path


def load_sync_state():
    state_path = os.path.join(AGENTBOARD_DIR, f"claude-sync-state.{HOST_ID}.json")
    try:
        with open(state_path) as f:
            raw_state = json.load(f)
    except Exception:
        return state_path, {}, False

    if not isinstance(raw_state, dict):
        return state_path, {}, False

    files = raw_state.get("files")
    if isinstance(files, dict):
        if raw_state.get("_collector_version") != __version__:
            if any(str(raw_state.get("_collector_version") or "") < release <= __version__
                   for release in REPARSE_ON_UPGRADE_RELEASES):
                log_sync(f"collector upgraded to {__version__}; invalidating sync cache")
                return state_path, {}, True
            log_sync(f"collector upgraded to {__version__}; preserving sync cache")
        return state_path, files, False
    legacy_files = {
        key: value
        for key, value in raw_state.items()
        if isinstance(key, str) and key != "_collector_version"
    }
    if legacy_files:
        if any(str(raw_state.get("_collector_version") or "") < release <= __version__
               for release in REPARSE_ON_UPGRADE_RELEASES):
            log_sync(f"collector upgraded to {__version__}; invalidating legacy sync cache")
            return state_path, {}, True
        log_sync(f"collector upgraded to {__version__}; preserving legacy sync cache")
        return state_path, legacy_files, False
    return state_path, {}, False


def save_sync_state(state_path, state):
    state_dir = os.path.dirname(state_path)
    if state_dir:
        os.makedirs(state_dir, exist_ok=True)
    with open(state_path, "w") as f:
        json.dump(
            {"_collector_version": __version__, "files": state},
            f,
            indent=2,
            sort_keys=True,
        )


def acquire_sync_lock():
    try:
        import fcntl
    except Exception:
        return None

    os.makedirs(AGENTBOARD_DIR, exist_ok=True)
    lock_file = open(SYNC_LOCK_PATH, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        return False
    return lock_file


def file_signature(path):
    stat_result = os.stat(path)
    return f"{stat_result.st_mtime_ns}:{stat_result.st_size}"


def parse_transcript(transcript, project_dir=""):
    """Parse a transcript file and return per-day stats."""
    days = parse_transcript_events(transcript, project_dir)
    results = {}
    for date_str, data in days.items():
        stats = build_stats_from_day(data, MAX_MINS_PER_DAY)
        if stats:
            results[date_str] = stats

    return results


def parse_transcript_events(transcript, project_dir=""):
    """Parse a transcript and return raw per-day events + additive stats."""
    days = defaultdict(make_day_bucket)
    seen_msg_ids = set()
    seen_tool_use_ids = set()

    with open(transcript, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue

            ts_str = entry.get("timestamp")
            if not ts_str:
                continue

            try:
                ts = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            except (ValueError, TypeError):
                continue

            date_key = ts.astimezone().strftime("%Y-%m-%d")
            day = days[date_key]
            accumulate_day_stats(
                day,
                project_dir,
                ts,
                entry,
                seen_msg_ids,
                seen_tool_use_ids,
            )

    return days


def build_summary(transcript_dir, target_dates=None):
    """Scan transcripts and return combined summary/session data."""
    all_sessions = []
    target_dates = set(target_dates) if target_dates else None
    merged_days = defaultdict(
        lambda: {
            "events": [],
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_read_tokens": 0,
            "cache_creation_tokens": 0,
            "user_msgs": 0,
            "assistant_msgs": 0,
            "lines_added": 0,
            "lines_removed": 0,
            "projects": set(),
            "tool_calls": 0,
            "tool_counts": defaultdict(int),
            "files_touched": set(),
            "session_count": 0,
        }
    )

    for filepath in iter_transcript_files(transcript_dir):
        try:
            line_count = sum(1 for _ in open(filepath, encoding="utf-8"))
            if line_count <= 2:
                continue
        except Exception:
            continue

        session_id = os.path.splitext(os.path.basename(filepath))[0]

        proj_dir = infer_project_dir(filepath, transcript_dir)

        try:
            day_data = parse_transcript_events(filepath, proj_dir)
        except Exception:
            continue

        for date_str, data in day_data.items():
            if target_dates is not None and date_str not in target_dates:
                continue

            events = sorted(data["events"], key=lambda e: e[1])
            if not events:
                continue

            session_windows = build_engaged_windows(
                events, CLAUDE_IDLE_GAP_SECS, SESSION_TAIL_SECS
            )
            session_active = int(sum(end - start for start, end in session_windows))
            session_entry = build_stats_from_day(data, MAX_MINS_PER_SESSION)
            if not session_entry:
                continue
            session_entry = {
                "date": date_str,
                "session_id": namespaced_session_id(session_id),
                **session_entry,
            }
            all_sessions.append(session_entry)

            merged = merged_days[date_str]
            merged["events"].extend(events)
            merged["input_tokens"] += data["input_tokens"]
            merged["output_tokens"] += data["output_tokens"]
            merged["cache_read_tokens"] += data["cache_read_tokens"]
            merged["cache_creation_tokens"] += data["cache_creation_tokens"]
            merged["user_msgs"] += data["user_msgs"]
            merged["assistant_msgs"] += data["assistant_msgs"]
            merged["lines_added"] += data["lines_added"]
            merged["lines_removed"] += data["lines_removed"]
            merged["projects"].update(data["projects"])
            merged["tool_calls"] += data["tool_calls"]
            for tool_name, count in data["tool_counts"].items():
                merged["tool_counts"][tool_name] += count
            merged["files_touched"].update(data["files_touched"])
            merged["session_count"] += 1

    totals = {
        "total_coding_mins": 0,
        "total_ai_mins": 0,
        "total_tokens": 0,
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "total_lines_changed": 0,
        "total_lines_added": 0,
        "total_lines_removed": 0,
        "total_sessions": 0,
        "total_messages": 0,
        "total_assistant_messages": 0,
        "total_tool_calls": 0,
        "total_files_touched": 0,
        "total_days": 0,
    }

    daily = {}
    for date_str, merged in merged_days.items():
        merged_events = sorted(merged["events"], key=lambda e: e[1])
        merged_windows = build_engaged_windows(
            merged_events, CLAUDE_IDLE_GAP_SECS, SESSION_TAIL_SECS
        )
        active_secs = int(sum(end - start for start, end in merged_windows))
        coding_mins = clamp_minutes(active_secs, MAX_MINS_PER_DAY)
        ai_mins = (
            max(1, int(merged["output_tokens"] / HUMAN_TOKENS_PER_MIN))
            if merged["output_tokens"] > 0
            else 0
        )

        totals["total_coding_mins"] += coding_mins
        totals["total_ai_mins"] += ai_mins
        totals["total_tokens"] += merged["input_tokens"] + merged["output_tokens"]
        totals["total_input_tokens"] += merged["input_tokens"]
        totals["total_output_tokens"] += merged["output_tokens"]
        totals["total_lines_changed"] += merged["lines_added"] - merged["lines_removed"]
        totals["total_lines_added"] += merged["lines_added"]
        totals["total_lines_removed"] += merged["lines_removed"]
        totals["total_sessions"] += merged["session_count"]
        totals["total_messages"] += merged["user_msgs"] + merged["assistant_msgs"]
        totals["total_assistant_messages"] += merged["assistant_msgs"]
        totals["total_tool_calls"] += merged["tool_calls"]
        totals["total_files_touched"] += len(merged["files_touched"])

        daily[date_str] = {
            "coding_time_mins": coding_mins,
            "ai_time_mins": ai_mins,
            "tokens_used": merged["input_tokens"] + merged["output_tokens"],
            "input_tokens": merged["input_tokens"],
            "output_tokens": merged["output_tokens"],
            "cache_read_tokens": merged["cache_read_tokens"],
            "cache_creation_tokens": merged["cache_creation_tokens"],
            "lines_changed": merged["lines_added"] - merged["lines_removed"],
            "lines_added": merged["lines_added"],
            "lines_removed": merged["lines_removed"],
            "sessions": merged["session_count"],
            "messages": merged["user_msgs"] + merged["assistant_msgs"],
            "assistant_messages": merged["assistant_msgs"],
            "projects": len(merged["projects"]),
            "tool_calls": merged["tool_calls"],
            "tool_breakdown": build_tool_breakdown(merged["tool_counts"]),
            "files_touched": len(merged["files_touched"]),
        }

    totals["total_days"] = len(merged_days)

    # Scale session coding_time_mins so per-day sums match daily totals.
    # Sessions computed independently can exceed the merged-daily figure
    # because overlapping activity windows are only deduplicated at the
    # daily level.
    from collections import defaultdict as _dd

    day_session_raw = _dd(int)
    for s in all_sessions:
        day_session_raw[s["date"]] += s["coding_time_mins"]

    for s in all_sessions:
        raw_day_total = day_session_raw[s["date"]]
        if raw_day_total > 0:
            daily_target = daily.get(s["date"], {}).get("coding_time_mins", 0)
            s["coding_time_mins"] = int(
                round(s["coding_time_mins"] * daily_target / raw_day_total)
            )
        # Same treatment for ai_time_mins
    day_session_ai_raw = _dd(int)
    for s in all_sessions:
        day_session_ai_raw[s["date"]] += s["ai_time_mins"]
    for s in all_sessions:
        raw_ai = day_session_ai_raw[s["date"]]
        if raw_ai > 0:
            daily_ai = daily.get(s["date"], {}).get("ai_time_mins", 0)
            s["ai_time_mins"] = int(
                round(s["ai_time_mins"] * daily_ai / raw_ai)
            )

    return {"summary": totals, "sessions": all_sessions, "daily": daily}


def summary_mode(transcript_dir, verbose=False):
    """Scan all transcripts and output combined summary + sessions JSON to stdout."""
    payload = build_summary(transcript_dir)
    if verbose:
        log_sync(
            f"summary complete: sessions={payload['summary'].get('total_sessions', 0)} days={payload['summary'].get('total_days', 0)}"
        )
    emit_json(payload)


def sync_mode(transcript_dir, verbose=False, force_rescan=False):
    config = load_config()
    if not config:
        if verbose:
            log_sync("missing config/token/api; aborting sync")
        return {
            "status": "config_error",
            "message": "Missing config/token/api",
            "transcript_dir": "",
            "scanned": 0,
            "skipped": 0,
            "synced": 0,
            "errors": 1,
        }
    transcript_roots = resolve_transcript_roots(transcript_dir)
    transcript_dir_label = ", ".join(transcript_roots)
    if not transcript_roots:
        if verbose:
            log_sync(f"transcript directory not found: {transcript_dir}")
        return {
            "status": "no_session_dir",
            "message": "No Claude transcript directory found",
            "transcript_dir": transcript_dir,
            "scanned": 0,
            "skipped": 0,
            "synced": 0,
            "errors": 0,
        }

    sync_lock = acquire_sync_lock()
    if sync_lock is False:
        if verbose:
            log_sync("another Claude sync is already running; skipping")
        return {
            "status": "skipped",
            "message": "Another Claude sync is already running",
            "transcript_dir": transcript_dir_label,
            "scanned": 0,
            "skipped": 0,
            "synced": 0,
            "errors": 0,
        }

    state_path, state, state_invalidated = load_sync_state()
    next_state = {}
    scanned = 0
    skipped = 0
    synced = 0
    errors = 0
    full_rescan_mode = bool(force_rescan or state_invalidated)
    current_session_ids = set()

    if verbose:
        log_sync(f"collector version {__version__}")
        if full_rescan_mode:
            if force_rescan:
                log_sync("force rescan enabled; ignoring cached transcript signatures")
            else:
                log_sync("full rescan enabled after collector upgrade")

    for transcript in iter_transcript_files(transcript_dir):
        scanned += 1
        try:
            signature = file_signature(transcript)
        except OSError as error:
            if verbose:
                log_sync(f"failed to stat {transcript}: {error}")
            continue

        if not full_rescan_mode and state.get(transcript) == signature:
            next_state[transcript] = signature
            skipped += 1
            continue

        try:
            session_id = os.path.splitext(os.path.basename(transcript))[0]
            current_session_ids.add(session_id)
            project_dir = infer_project_dir(transcript, transcript_dir)
            raw_days = parse_transcript_events(transcript, project_dir)
            day_stats = {}
            for date_str, data in raw_days.items():
                stats = build_stats_from_day(data, MAX_MINS_PER_DAY)
                if stats:
                    day_stats[date_str] = stats
            upload_settled = True
            for date_str, stats in day_stats.items():
                if verbose:
                    log_sync(
                        "checking upload "
                        f"{transcript} date={date_str} "
                        f"coding={stats.get('coding_time_mins', 0)} "
                        f"messages={stats.get('messages', 0)} "
                        f"tool_calls={stats.get('tool_calls', 0)} "
                        f"files_touched={stats.get('files_touched', 0)} "
                        f"tokens={stats.get('tokens_used', 0)} "
                        f"first={stats.get('first_event_at')} "
                        f"last={stats.get('last_event_at')} "
                        f"windows={len(stats.get('engaged_windows', []) or [])}"
                    )
                response = post_session(
                    config,
                    session_id,
                    date_str,
                    stats,
                    full_rescan=full_rescan_mode,
                )
                if not isinstance(response, dict) or (
                    "checkin" not in response and response.get("skipped") != "unchanged_payload"
                ):
                    upload_settled = False
                if not isinstance(response, dict) or response.get("skipped") != "unchanged_payload":
                    synced += 1
        except Exception as error:
            log_sync_error(f"failed to sync {transcript}", error)
            errors += 1
            continue
        if upload_settled:
            next_state[transcript] = signature

    if full_rescan_mode:
        try:
            if verbose:
                log_sync(
                    f"posting inventory for {len(current_session_ids)} Claude sessions"
                )
            post_inventory(
                config,
                current_session_ids,
                full_rescan=True,
            )
        except Exception as error:
            log_sync_error("failed to post inventory", error)
            errors += 1

    try:
        save_sync_state(state_path, next_state)
    except Exception as error:
        if verbose:
            log_sync(f"failed to save sync state {state_path}: {error}")
        return {
            "status": "error",
            "message": f"Failed to save sync state: {error}",
            "transcript_dir": transcript_dir_label,
            "scanned": scanned,
            "skipped": skipped,
            "synced": synced,
            "errors": max(1, errors),
        }

    if verbose:
        log_sync(
            f"scan complete: scanned={scanned} skipped={skipped} synced={synced} state={state_path}"
        )
    if errors == 0:
        mark_last_success()

    status = "success"
    message = "Sync complete"
    if scanned == 0:
        status = "no_sessions"
        message = "No Claude transcripts found"
    elif errors > 0 and synced == 0:
        status = "error"
        message = "All sync attempts failed"
    elif errors > 0:
        status = "partial"
        message = "Sync completed with some errors"

    return {
        "status": status,
        "message": message,
        "transcript_dir": transcript_dir_label,
        "scanned": scanned,
        "skipped": skipped,
        "synced": synced,
        "errors": errors,
    }


def daemon_mode(transcript_dir):
    log_sync(f"collector version {__version__}")
    while True:
        try:
            sync_mode(transcript_dir)
        except Exception as error:
            log_sync_error("daemon sync iteration failed", error)
        time.sleep(SYNC_INTERVAL_SECS)


def main():
    args = sys.argv[1:]
    json_output = False
    force_rescan = False
    filtered_args = []
    for value in args:
        if value == "--json":
            json_output = True
        elif value == "--force-rescan":
            force_rescan = True
        else:
            filtered_args.append(value)
    args = filtered_args

    if len(args) >= 1 and args[0] == "--summary":
        summary_mode(args[1] if len(args) >= 2 else "", verbose=True)
        return 0

    if len(args) >= 1 and args[0] == "--sync":
        result = sync_mode(args[1] if len(args) >= 2 else "", verbose=True, force_rescan=force_rescan)
        if json_output:
            emit_json(result)
        if result["status"] in ("success", "partial", "no_sessions", "no_session_dir", "skipped"):
            return 0
        return 1

    if len(args) >= 1 and args[0] == "--daemon":
        if force_rescan:
            log_sync("ignoring --force-rescan in daemon mode")
        daemon_mode(args[1] if len(args) >= 2 else "")
        return 0

    if len(args) < 2:
        return 0

    session_id = args[0]
    transcript = args[1]

    config = load_config()
    if not config:
        return 0

    if not transcript or not os.path.exists(transcript):
        return 0

    project_dir = args[2] if len(args) > 2 and args[2] else ""
    log_sync(f"collector version {__version__}")
    day_stats = parse_transcript(transcript, project_dir)

    for date_str, stats in day_stats.items():
        try:
            post_session(
                config,
                session_id,
                date_str,
                stats,
                full_rescan=False,
            )
        except Exception as error:
            log_sync_error(f"failed to post session {session_id}:{date_str}", error)

    return 0


if __name__ == "__main__":
    sys.exit(main())
