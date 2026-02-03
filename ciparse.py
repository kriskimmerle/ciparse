#!/usr/bin/env python3
"""ciparse — CI/CD Log Error Extractor.

Extracts actionable errors from verbose CI/CD logs.
Supports GitHub Actions, GitLab CI, and generic log formats.
Cuts through noise to show you what actually failed and why.

Zero dependencies. Python 3.9+.

Usage:
    gh run view --log-failed | ciparse
    ciparse build.log
    ciparse --format github build.log
    ciparse --json build.log
    ciparse --suggest build.log
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional


__version__ = "0.1.0"


# ── ANSI Stripping ────────────────────────────────────────────────────────────

ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\x1b\].*?\x07")


def strip_ansi(text: str) -> str:
    """Remove ANSI escape codes."""
    return ANSI_RE.sub("", text)


# ── Log Format Detection ─────────────────────────────────────────────────────

class LogFormat(Enum):
    GITHUB = "github"
    GITLAB = "gitlab"
    GENERIC = "generic"


def detect_format(lines: list[str]) -> LogFormat:
    """Auto-detect CI log format from content."""
    sample = "\n".join(lines[:100])

    # GitHub Actions markers
    gh_markers = [
        "##[group]",
        "##[endgroup]",
        "##[error]",
        "##[warning]",
        "::error::",
        "::warning::",
        "Run ",
        "##[section]",
    ]
    gh_score = sum(1 for m in gh_markers if m in sample)

    # GitHub Actions timestamp format: 2024-01-15T10:30:45.1234567Z
    gh_ts = len(re.findall(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z", sample))

    # GitLab CI markers
    gl_markers = [
        "section_start:",
        "section_end:",
        "\x1b[0K",  # GitLab's line clear
        "$ ",  # GitLab command echo
        "Running with gitlab-runner",
        "Preparing the",
        "Getting source from",
    ]
    gl_score = sum(1 for m in gl_markers if m in sample)

    if gh_score >= 2 or gh_ts >= 3:
        return LogFormat.GITHUB
    elif gl_score >= 2:
        return LogFormat.GITLAB
    return LogFormat.GENERIC


# ── Error Categories ──────────────────────────────────────────────────────────

class ErrorCategory(Enum):
    COMPILATION = "compilation"
    TEST_FAILURE = "test_failure"
    DEPENDENCY = "dependency"
    PERMISSION = "permission"
    TIMEOUT = "timeout"
    NETWORK = "network"
    CONFIGURATION = "configuration"
    RESOURCE = "resource"
    SYNTAX = "syntax"
    RUNTIME = "runtime"
    DOCKER = "docker"
    AUTHENTICATION = "authentication"
    NOT_FOUND = "not_found"
    VERSION = "version"
    UNKNOWN = "unknown"


# ── Data Structures ───────────────────────────────────────────────────────────

@dataclass
class ErrorBlock:
    """A distinct error extracted from CI logs."""
    category: ErrorCategory
    summary: str
    detail: list[str] = field(default_factory=list)
    step: Optional[str] = None
    exit_code: Optional[int] = None
    file: Optional[str] = None
    line_num: Optional[int] = None
    suggestion: Optional[str] = None
    raw_lines: tuple[int, int] = (0, 0)  # start, end line in original log

    def to_dict(self) -> dict:
        d = {
            "category": self.category.value,
            "summary": self.summary,
        }
        if self.detail:
            d["detail"] = self.detail
        if self.step:
            d["step"] = self.step
        if self.exit_code is not None:
            d["exit_code"] = self.exit_code
        if self.file:
            d["file"] = self.file
        if self.line_num is not None:
            d["line"] = self.line_num
        if self.suggestion:
            d["suggestion"] = self.suggestion
        if self.raw_lines != (0, 0):
            d["log_lines"] = list(self.raw_lines)
        return d


@dataclass
class StepInfo:
    """Information about a CI step/job."""
    name: str
    status: str  # "pass", "fail", "error"
    duration: Optional[str] = None
    exit_code: Optional[int] = None
    start_line: int = 0
    end_line: int = 0


@dataclass
class ParseResult:
    """Complete parse result."""
    format: LogFormat
    errors: list[ErrorBlock] = field(default_factory=list)
    steps: list[StepInfo] = field(default_factory=list)
    total_lines: int = 0
    failed_step: Optional[str] = None
    exit_code: Optional[int] = None

    def to_dict(self) -> dict:
        d = {
            "format": self.format.value,
            "total_lines": self.total_lines,
            "error_count": len(self.errors),
            "errors": [e.to_dict() for e in self.errors],
        }
        if self.steps:
            d["steps"] = [
                {"name": s.name, "status": s.status, "exit_code": s.exit_code}
                for s in self.steps
            ]
        if self.failed_step:
            d["failed_step"] = self.failed_step
        if self.exit_code is not None:
            d["exit_code"] = self.exit_code
        return d


# ── Error Pattern Matchers ────────────────────────────────────────────────────

ERROR_PATTERNS: list[tuple[str, ErrorCategory, str]] = [
    # Compilation errors
    (r"error\[E\d+\]:", ErrorCategory.COMPILATION, "Rust compilation error"),
    (r"error: (?:aborting due to|could not compile)", ErrorCategory.COMPILATION, "Rust compilation failed"),
    (r"(?:gcc|g\+\+|clang|cc).*error:", ErrorCategory.COMPILATION, "C/C++ compilation error"),
    (r"error TS\d+:", ErrorCategory.COMPILATION, "TypeScript compilation error"),
    (r"error CS\d+:", ErrorCategory.COMPILATION, "C# compilation error"),
    (r"BUILD FAILED", ErrorCategory.COMPILATION, "Build failed"),
    (r"COMPILE ERROR", ErrorCategory.COMPILATION, "Compilation error"),
    (r"javac.*error", ErrorCategory.COMPILATION, "Java compilation error"),
    (r"go build.*:", ErrorCategory.COMPILATION, "Go build error"),
    (r"cargo build.*error", ErrorCategory.COMPILATION, "Cargo build error"),

    # Test failures
    (r"FAILED\s+\[.*test", ErrorCategory.TEST_FAILURE, "Test failure"),
    (r"FAIL[:\s]+(?:test_|Test)", ErrorCategory.TEST_FAILURE, "Test failure"),
    (r"(?:pytest|py\.test).*(?:failed|error)", ErrorCategory.TEST_FAILURE, "pytest failure"),
    (r"\d+ (?:tests? )?failed", ErrorCategory.TEST_FAILURE, "Test failures"),
    (r"FAILURES?$", ErrorCategory.TEST_FAILURE, "Test failure"),
    (r"AssertionError|AssertionFailedError", ErrorCategory.TEST_FAILURE, "Assertion failed"),
    (r"Expected .* but (?:got|received|was)", ErrorCategory.TEST_FAILURE, "Assertion mismatch"),
    (r"jest.*fail|FAIL\s+.*\.test\.", ErrorCategory.TEST_FAILURE, "Jest test failure"),
    (r"rspec.*fail|\d+ examples?, \d+ failures?", ErrorCategory.TEST_FAILURE, "RSpec failure"),
    (r"--- FAIL:", ErrorCategory.TEST_FAILURE, "Go test failure"),
    (r"test result: FAILED", ErrorCategory.TEST_FAILURE, "Rust test failure"),

    # Dependency errors
    (r"Could not (?:find|resolve|download).*(?:artifact|dependency|package|module)", ErrorCategory.DEPENDENCY, "Dependency resolution failed"),
    (r"(?:npm|yarn|pnpm)\s+ERR!", ErrorCategory.DEPENDENCY, "Package manager error"),
    (r"pip.*(?:error|ERROR|No matching distribution)", ErrorCategory.DEPENDENCY, "pip error"),
    (r"No matching distribution found", ErrorCategory.DEPENDENCY, "Package not found"),
    (r"ModuleNotFoundError|ImportError", ErrorCategory.DEPENDENCY, "Missing Python module"),
    (r"Cannot find module", ErrorCategory.DEPENDENCY, "Missing Node module"),
    (r"could not resolve dependency", ErrorCategory.DEPENDENCY, "Dependency conflict"),
    (r"ERESOLVE|peer dep", ErrorCategory.DEPENDENCY, "npm dependency conflict"),
    (r"requirements.*conflict|incompatible", ErrorCategory.DEPENDENCY, "Requirements conflict"),
    (r"cargo.*error.*could not compile|unresolved import", ErrorCategory.DEPENDENCY, "Cargo dependency error"),
    (r"go: .*@.*: (?:reading|verifying)", ErrorCategory.DEPENDENCY, "Go module error"),

    # Permission errors
    (r"Permission denied", ErrorCategory.PERMISSION, "Permission denied"),
    (r"EACCES|EPERM", ErrorCategory.PERMISSION, "Permission error"),
    (r"Operation not permitted", ErrorCategory.PERMISSION, "Operation not permitted"),
    (r"sudo.*required|must be root", ErrorCategory.PERMISSION, "Requires elevated permissions"),

    # Timeout
    (r"(?:timed? ?out|timeout)(?:ed)?", ErrorCategory.TIMEOUT, "Operation timed out"),
    (r"deadline exceeded", ErrorCategory.TIMEOUT, "Deadline exceeded"),
    (r"Job was cancelled|cancelled after", ErrorCategory.TIMEOUT, "Job cancelled (likely timeout)"),

    # Network errors
    (r"(?:ECONNREFUSED|ECONNRESET|ETIMEDOUT|ENOTFOUND)", ErrorCategory.NETWORK, "Network connection error"),
    (r"(?:Could not|Unable to|Failed to)\s+(?:connect|reach|resolve|download)", ErrorCategory.NETWORK, "Network error"),
    (r"(?:SSL|TLS|certificate).*(?:error|fail|expired|verify)", ErrorCategory.NETWORK, "SSL/TLS error"),
    (r"(?:HTTP|https?://)\s*(?:4\d{2}|5\d{2})", ErrorCategory.NETWORK, "HTTP error"),
    (r"curl.*(?:error|fail)", ErrorCategory.NETWORK, "curl error"),
    (r"fetch failed|network request failed", ErrorCategory.NETWORK, "Fetch failed"),

    # Configuration
    (r"(?:Invalid|Missing|Bad)\s+(?:configuration|config|setting|option)", ErrorCategory.CONFIGURATION, "Configuration error"),
    (r"(?:Missing|Undefined|Unset)\s+(?:required\s+)?(?:environment\s+)?variable", ErrorCategory.CONFIGURATION, "Missing environment variable"),
    (r"(?:YAML|JSON|TOML|XML)\s+(?:parse|syntax)\s+error", ErrorCategory.CONFIGURATION, "Config parse error"),
    (r"(?:Unknown|Invalid|Unexpected)\s+(?:key|option|argument|flag)", ErrorCategory.CONFIGURATION, "Invalid configuration option"),

    # Resource
    (r"(?:out of|insufficient)\s+(?:memory|disk|space)", ErrorCategory.RESOURCE, "Resource exhaustion"),
    (r"(?:ENOMEM|ENOSPC|MemoryError|OOM)", ErrorCategory.RESOURCE, "Out of memory/disk"),
    (r"no space left on device", ErrorCategory.RESOURCE, "Disk full"),
    (r"(?:JavaScript heap|heap)\s+out of memory", ErrorCategory.RESOURCE, "Heap out of memory"),

    # Syntax errors
    (r"SyntaxError:", ErrorCategory.SYNTAX, "Python syntax error"),
    (r"IndentationError:", ErrorCategory.SYNTAX, "Python indentation error"),
    (r"Unexpected token", ErrorCategory.SYNTAX, "JavaScript syntax error"),
    (r"Parse error:", ErrorCategory.SYNTAX, "Parse error"),

    # Runtime errors
    (r"(?:Traceback|RuntimeError|TypeError|ValueError|KeyError|IndexError|AttributeError|NameError|FileNotFoundError|OSError):", ErrorCategory.RUNTIME, "Python runtime error"),
    (r"(?:ReferenceError|RangeError|EvalError):", ErrorCategory.RUNTIME, "JavaScript runtime error"),
    (r"panic:", ErrorCategory.RUNTIME, "Go panic"),
    (r"(?:NullPointerException|ClassNotFoundException|NoSuchMethodError):", ErrorCategory.RUNTIME, "Java runtime error"),
    (r"(?:SIGSEGV|segmentation fault|core dumped|Segfault)", ErrorCategory.RUNTIME, "Segmentation fault"),

    # Docker
    (r"docker.*(?:error|fail|not found)", ErrorCategory.DOCKER, "Docker error"),
    (r"(?:manifest|image).*not found", ErrorCategory.DOCKER, "Docker image not found"),
    (r"(?:Cannot|unable to)\s+pull", ErrorCategory.DOCKER, "Docker pull failed"),
    (r"Dockerfile.*(?:error|fail)", ErrorCategory.DOCKER, "Dockerfile error"),

    # Authentication
    (r"(?:401|403|unauthorized|forbidden|authentication failed)", ErrorCategory.AUTHENTICATION, "Authentication error"),
    (r"(?:invalid|expired|missing)\s+(?:token|credential|key|password)", ErrorCategory.AUTHENTICATION, "Credential error"),
    (r"(?:GITHUB_TOKEN|NPM_TOKEN|DOCKER_PASSWORD).*(?:not set|missing|invalid)", ErrorCategory.AUTHENTICATION, "Missing CI secret"),

    # Not found
    (r"(?:command |binary )?not found", ErrorCategory.NOT_FOUND, "Command not found"),
    (r"No such file or directory", ErrorCategory.NOT_FOUND, "File not found"),
    (r"(?:ENOENT)", ErrorCategory.NOT_FOUND, "File not found"),

    # Version
    (r"(?:unsupported|incompatible|requires)\s+(?:version|python|node|java|go|ruby)", ErrorCategory.VERSION, "Version incompatibility"),
    (r"(?:minimum|required)\s+version", ErrorCategory.VERSION, "Version requirement not met"),
    (r"(?:deprecated|removed)\s+(?:in|since)", ErrorCategory.VERSION, "Deprecated feature"),
]

# Compiled patterns for performance
COMPILED_ERROR_PATTERNS = [
    (re.compile(p, re.IGNORECASE), cat, desc)
    for p, cat, desc in ERROR_PATTERNS
]


# ── Fix Suggestions ──────────────────────────────────────────────────────────

SUGGESTIONS: dict[ErrorCategory, list[tuple[str, str]]] = {
    ErrorCategory.DEPENDENCY: [
        (r"No matching distribution found for (.+)", "Check package name spelling and Python version compatibility. Try: pip install {0} --pre"),
        (r"ModuleNotFoundError: No module named '(\w+)'", "Add '{0}' to requirements.txt or pyproject.toml"),
        (r"Cannot find module '([^']+)'", "Run: npm install {0}"),
        (r"ERESOLVE", "Try: npm install --legacy-peer-deps"),
        (r"npm ERR! peer dep", "Try: npm install --force  (or fix peer dependency versions)"),
        (r"pip.*error", "Check requirements.txt for typos or version constraints"),
    ],
    ErrorCategory.PERMISSION: [
        (r"Permission denied.*(/[^\s]+)", "Check file permissions: chmod +x {0}"),
        (r"EACCES.*(/[^\s]+)", "Check directory permissions or use --prefix for npm"),
    ],
    ErrorCategory.NOT_FOUND: [
        (r"(\w+): (?:command )?not found", "Install '{0}' or add it to your CI setup step"),
        (r"No such file or directory.*?([^\s:]+)", "Check path '{0}' exists. May need a prior build/checkout step."),
    ],
    ErrorCategory.AUTHENTICATION: [
        (r"GITHUB_TOKEN", "Set GITHUB_TOKEN in repository secrets (Settings → Secrets → Actions)"),
        (r"NPM_TOKEN", "Set NPM_TOKEN in repository secrets for publishing"),
        (r"401|unauthorized", "Check that authentication tokens/secrets are configured and not expired"),
        (r"403|forbidden", "Check repository permissions and access rights"),
    ],
    ErrorCategory.RESOURCE: [
        (r"heap out of memory", "Increase Node.js memory: NODE_OPTIONS=--max-old-space-size=4096"),
        (r"no space left", "Clean caches or increase runner disk. Try actions/cache with smaller key."),
        (r"OOM|MemoryError", "Consider using a larger runner or reducing parallel jobs"),
    ],
    ErrorCategory.NETWORK: [
        (r"ECONNREFUSED", "Service not reachable. Check if it's running and the port is correct."),
        (r"certificate.*(?:expired|verify)", "Update CA certificates or set NODE_TLS_REJECT_UNAUTHORIZED=0 for testing"),
        (r"ETIMEDOUT|timed? ?out", "Check network connectivity. May need retry logic or longer timeout."),
    ],
    ErrorCategory.TIMEOUT: [
        (r"timed? ?out|deadline", "Increase timeout in CI config. GitHub Actions default is 360 minutes."),
        (r"cancelled", "Job was cancelled — check if a timeout or concurrent run limit was hit"),
    ],
    ErrorCategory.DOCKER: [
        (r"image.*not found|manifest.*not found", "Check image name and tag. Verify registry access."),
        (r"Cannot.*pull|unable.*pull", "Check registry credentials and image availability"),
    ],
    ErrorCategory.VERSION: [
        (r"python", "Check python-version in setup-python action matches requirements"),
        (r"node", "Check node-version in setup-node action matches package.json engines"),
    ],
    ErrorCategory.TEST_FAILURE: [
        (r"", "Review test output above for assertion details. Run tests locally to reproduce."),
    ],
    ErrorCategory.COMPILATION: [
        (r"", "Fix the compilation error shown above, then push again."),
    ],
}


def get_suggestion(error: ErrorBlock) -> Optional[str]:
    """Get a fix suggestion for an error."""
    suggestions = SUGGESTIONS.get(error.category, [])
    # Only use summary for pattern matching to avoid polluted suggestions
    text = error.summary

    for pattern, template in suggestions:
        if not pattern:
            return template
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            try:
                return template.format(*match.groups()) if match.groups() else template
            except (IndexError, KeyError):
                return template

    return None


# ── GitHub Actions Parser ─────────────────────────────────────────────────────

# GHA timestamp pattern
GHA_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d+Z\s*")

# GHA step marker (from gh run view --log output)
GHA_STEP_RE = re.compile(r"^(.+?)\t(.+)$")

# GHA group markers
GHA_GROUP_RE = re.compile(r"##\[group\](.*)")
GHA_ENDGROUP_RE = re.compile(r"##\[endgroup\]")
GHA_ERROR_RE = re.compile(r"##\[error\](.*)")
GHA_WARNING_RE = re.compile(r"##\[warning\](.*)")

# GHA annotation format
GHA_ANNOTATION_RE = re.compile(r"::error\s*(.*?)::(.*)")

# Exit code
EXIT_CODE_RE = re.compile(r"(?:exit(?:ed)?\s+(?:with\s+)?(?:code\s+)?|return(?:ed)?\s+(?:code\s+)?|status\s+)(\d+)", re.IGNORECASE)
PROCESS_EXIT_RE = re.compile(r"Process completed with exit code (\d+)")


def parse_github_actions(lines: list[str]) -> ParseResult:
    """Parse GitHub Actions log output."""
    result = ParseResult(format=LogFormat.GITHUB, total_lines=len(lines))

    current_step: Optional[str] = None
    current_group: Optional[str] = None
    error_lines: list[tuple[int, str]] = []  # (line_num, clean_line)
    step_statuses: dict[str, str] = {}

    # First pass: extract structure and error annotations
    for i, raw_line in enumerate(lines):
        line = strip_ansi(raw_line).strip()
        if not line:
            continue

        # Remove timestamp
        line = GHA_TS_RE.sub("", line)

        # Check for step context (from `gh run view --log` format: "step_name\tcontent")
        step_match = GHA_STEP_RE.match(line)
        if step_match:
            step_name = step_match.group(1).strip()
            content = step_match.group(2).strip()
            if step_name != current_step:
                current_step = step_name
                if current_step not in step_statuses:
                    step_statuses[current_step] = "pass"
            line = content

        # Group markers
        group_match = GHA_GROUP_RE.match(line)
        if group_match:
            current_group = group_match.group(1).strip()
            continue
        if GHA_ENDGROUP_RE.match(line):
            current_group = None
            continue

        # Error annotations
        error_match = GHA_ERROR_RE.match(line)
        if error_match:
            msg = error_match.group(1).strip()
            error = ErrorBlock(
                category=ErrorCategory.UNKNOWN,
                summary=msg,
                step=current_step,
                raw_lines=(i + 1, i + 1),
            )
            _categorize_error(error)
            error.suggestion = get_suggestion(error)
            result.errors.append(error)
            if current_step:
                step_statuses[current_step] = "fail"
            continue

        # Annotation format
        ann_match = GHA_ANNOTATION_RE.match(line)
        if ann_match:
            params_str = ann_match.group(1).strip()
            msg = ann_match.group(2).strip()
            file_match = re.search(r"file=([^,]+)", params_str)
            line_match = re.search(r"line=(\d+)", params_str)
            error = ErrorBlock(
                category=ErrorCategory.UNKNOWN,
                summary=msg,
                step=current_step,
                file=file_match.group(1) if file_match else None,
                line_num=int(line_match.group(1)) if line_match else None,
                raw_lines=(i + 1, i + 1),
            )
            _categorize_error(error)
            error.suggestion = get_suggestion(error)
            result.errors.append(error)
            if current_step:
                step_statuses[current_step] = "fail"
            continue

        # Exit code
        exit_match = PROCESS_EXIT_RE.search(line)
        if exit_match:
            code = int(exit_match.group(1))
            if code != 0:
                if current_step:
                    step_statuses[current_step] = "fail"
                result.exit_code = code
                result.failed_step = current_step
            continue

        # Collect potential error lines
        error_lines.append((i, line))

    # Second pass: find error patterns in collected lines
    _extract_errors_from_lines(error_lines, result, current_step)

    # Build step list
    for name, status in step_statuses.items():
        result.steps.append(StepInfo(name=name, status=status))

    # Deduplicate errors
    _deduplicate_errors(result)

    return result


# ── GitLab CI Parser ──────────────────────────────────────────────────────────

GL_SECTION_START_RE = re.compile(r"section_start:\d+:(\w+)")
GL_SECTION_END_RE = re.compile(r"section_end:\d+:(\w+)")
GL_COMMAND_RE = re.compile(r"^\$ (.+)")


def parse_gitlab_ci(lines: list[str]) -> ParseResult:
    """Parse GitLab CI log output."""
    result = ParseResult(format=LogFormat.GITLAB, total_lines=len(lines))

    current_section: Optional[str] = None
    error_lines: list[tuple[int, str]] = []

    for i, raw_line in enumerate(lines):
        line = strip_ansi(raw_line).strip()
        if not line:
            continue

        # Section markers
        sec_start = GL_SECTION_START_RE.search(line)
        if sec_start:
            current_section = sec_start.group(1)
            continue
        sec_end = GL_SECTION_END_RE.search(line)
        if sec_end:
            current_section = None
            continue

        # Exit code
        exit_match = EXIT_CODE_RE.search(line)
        if exit_match:
            code = int(exit_match.group(1))
            if code != 0:
                result.exit_code = code
                result.failed_step = current_section

        error_lines.append((i, line))

    _extract_errors_from_lines(error_lines, result, None)
    _deduplicate_errors(result)

    return result


# ── Generic Parser ────────────────────────────────────────────────────────────

def parse_generic(lines: list[str]) -> ParseResult:
    """Parse generic CI/build log output."""
    result = ParseResult(format=LogFormat.GENERIC, total_lines=len(lines))

    error_lines = []
    for i, raw_line in enumerate(lines):
        line = strip_ansi(raw_line).strip()
        if not line:
            continue
        error_lines.append((i, line))

    _extract_errors_from_lines(error_lines, result, None)
    _deduplicate_errors(result)

    # Look for exit code
    for _, line in error_lines:
        exit_match = EXIT_CODE_RE.search(line)
        if exit_match:
            code = int(exit_match.group(1))
            if code != 0:
                result.exit_code = code

    return result


# ── Shared Extraction Logic ──────────────────────────────────────────────────

# Python traceback detection
TRACEBACK_START_RE = re.compile(r"Traceback \(most recent call last\)")
TRACEBACK_FILE_RE = re.compile(r'^\s+File "(.+)", line (\d+)')

# Error line detection (generic)
ERROR_LINE_RE = re.compile(r"(?:^|\s)(error|Error|ERROR|fatal|Fatal|FATAL|FAILED|FAILURE)[\s:]+(.+)", re.IGNORECASE)

# File:line reference
FILE_LINE_RE = re.compile(r"([^\s:]+\.\w+):(\d+)(?::(\d+))?")


def _extract_errors_from_lines(
    lines: list[tuple[int, str]],
    result: ParseResult,
    default_step: Optional[str],
) -> None:
    """Extract error blocks from log lines."""
    i = 0
    seen_summaries: set[str] = set()

    while i < len(lines):
        line_num, line = lines[i]

        # Python traceback
        if TRACEBACK_START_RE.search(line):
            tb_lines = [line]
            j = i + 1
            tb_file = None
            tb_line = None
            error_msg = None

            while j < len(lines):
                _, tb_content = lines[j]
                tb_lines.append(tb_content)

                file_match = TRACEBACK_FILE_RE.match(tb_content)
                if file_match:
                    tb_file = file_match.group(1)
                    tb_line = int(file_match.group(2))

                # Error message line (not indented, contains Error)
                if not tb_content.startswith(" ") and "Error" in tb_content:
                    error_msg = tb_content
                    break
                j += 1

            if error_msg and error_msg not in seen_summaries:
                seen_summaries.add(error_msg)
                error = ErrorBlock(
                    category=ErrorCategory.RUNTIME,
                    summary=error_msg,
                    detail=tb_lines[-5:] if len(tb_lines) > 5 else tb_lines,
                    step=default_step,
                    file=tb_file,
                    line_num=tb_line,
                    raw_lines=(line_num + 1, (lines[j][0] + 1) if j < len(lines) else line_num + 1),
                )
                _categorize_error(error)
                error.suggestion = get_suggestion(error)
                result.errors.append(error)
            i = j + 1
            continue

        # Pattern-based error detection
        matched = False
        for compiled_re, category, desc in COMPILED_ERROR_PATTERNS:
            if compiled_re.search(line):
                # Skip if it's just a pattern definition (inside quotes/regex)
                if _is_pattern_definition(line):
                    break

                # Check if this is a continuation of a multi-line error block
                # (e.g., consecutive "npm ERR!" lines, consecutive compiler errors)
                is_continuation = False
                if result.errors:
                    last = result.errors[-1]
                    if last.category == category and last.raw_lines[1] >= line_num:
                        # Same category, adjacent lines → append as detail
                        if len(last.detail) < 8:
                            last.detail.append(line)
                        last.raw_lines = (last.raw_lines[0], line_num + 1)
                        is_continuation = True
                        matched = True
                        break

                summary = line[:200]
                if summary in seen_summaries:
                    break
                seen_summaries.add(summary)

                # Gather context (next few lines that AREN'T themselves errors)
                detail = []
                for k in range(1, 4):
                    if i + k < len(lines):
                        _, ctx = lines[i + k]
                        if ctx.strip():
                            detail.append(ctx)

                # Extract file reference
                file_ref = FILE_LINE_RE.search(line)

                error = ErrorBlock(
                    category=category,
                    summary=summary,
                    detail=detail[:3],
                    step=default_step,
                    file=file_ref.group(1) if file_ref else None,
                    line_num=int(file_ref.group(2)) if file_ref else None,
                    raw_lines=(line_num + 1, line_num + 1),
                )
                error.suggestion = get_suggestion(error)
                result.errors.append(error)
                matched = True
                break

        i += 1


def _is_pattern_definition(line: str) -> bool:
    """Check if a line is a pattern definition (regex, string literal) rather than real error."""
    indicators = [
        'r"', "r'", 're.compile', 'Pattern', 'PATTERN',
        '= "', "= '", '": "', "': '",
    ]
    for ind in indicators:
        if ind in line:
            # Only skip if the error keyword appears within quotes
            return True
    return False


def _categorize_error(error: ErrorBlock) -> None:
    """Categorize an error if it's currently UNKNOWN."""
    if error.category != ErrorCategory.UNKNOWN:
        return

    text = error.summary + " ".join(error.detail)
    for compiled_re, category, _ in COMPILED_ERROR_PATTERNS:
        if compiled_re.search(text):
            error.category = category
            return


def _deduplicate_errors(result: ParseResult) -> None:
    """Remove duplicate and redundant errors."""
    # Phase 1: exact dedup
    seen = set()
    unique = []
    for e in result.errors:
        key = (e.category, e.summary[:100])
        if key not in seen:
            seen.add(key)
            unique.append(e)

    # Phase 2: remove GHA boilerplate errors
    unique = [e for e in unique if not re.match(
        r"^Process completed with exit code \d+$", e.summary.strip()
    )]

    # Phase 3: collapse related errors within same category
    # If multiple errors in same category share significant text overlap, keep the most informative
    collapsed = []
    skip_indices: set[int] = set()

    for i, e1 in enumerate(unique):
        if i in skip_indices:
            continue
        for j, e2 in enumerate(unique):
            if j <= i or j in skip_indices:
                continue
            if e1.category != e2.category:
                continue
            s1 = e1.summary.strip()
            s2 = e2.summary.strip()
            # If one summary is contained in the other, keep the longer/more specific one
            if s1 in s2:
                skip_indices.add(i)
                break
            elif s2 in s1:
                skip_indices.add(j)
            # If they share a file reference, they're about the same error
            elif e1.file and e1.file == e2.file and e1.line_num and e1.line_num == e2.line_num:
                skip_indices.add(j)
            # If they share significant words (>60% overlap), likely same error
            else:
                words1 = set(re.findall(r'\w{3,}', s1.lower()))
                words2 = set(re.findall(r'\w{3,}', s2.lower()))
                if words1 and words2:
                    overlap = len(words1 & words2) / min(len(words1), len(words2))
                    if overlap > 0.6:
                        # Keep the one with more detail or a file reference
                        if e2.file and not e1.file:
                            skip_indices.add(i)
                            break
                        else:
                            skip_indices.add(j)
        if i not in skip_indices:
            collapsed.append(e1)

    # Phase 4: filter purely decorative lines (pytest/test summary borders)
    result.errors = [
        e for e in collapsed
        if not re.match(r"^[=\-]{10,}.*[=\-]{10,}$", e.summary.strip())
    ]


# ── Output Formatters ─────────────────────────────────────────────────────────

BOLD = "\033[1m"
RESET = "\033[0m"
RED = "\033[91m"
YELLOW = "\033[93m"
GREEN = "\033[92m"
CYAN = "\033[36m"
GRAY = "\033[90m"
DIM = "\033[2m"

CATEGORY_EMOJI = {
    ErrorCategory.COMPILATION: "🔨",
    ErrorCategory.TEST_FAILURE: "🧪",
    ErrorCategory.DEPENDENCY: "📦",
    ErrorCategory.PERMISSION: "🔒",
    ErrorCategory.TIMEOUT: "⏰",
    ErrorCategory.NETWORK: "🌐",
    ErrorCategory.CONFIGURATION: "⚙️",
    ErrorCategory.RESOURCE: "💾",
    ErrorCategory.SYNTAX: "📝",
    ErrorCategory.RUNTIME: "💥",
    ErrorCategory.DOCKER: "🐳",
    ErrorCategory.AUTHENTICATION: "🔑",
    ErrorCategory.NOT_FOUND: "🔍",
    ErrorCategory.VERSION: "📌",
    ErrorCategory.UNKNOWN: "❓",
}


def format_text_output(
    result: ParseResult,
    show_suggestions: bool = False,
    use_color: bool = True,
) -> str:
    """Format parse result as human-readable text."""
    lines = []

    b = BOLD if use_color else ""
    r = RESET if use_color else ""
    red = RED if use_color else ""
    green = GREEN if use_color else ""
    gray = GRAY if use_color else ""
    cyan = CYAN if use_color else ""
    dim = DIM if use_color else ""

    lines.append(f"\n{b}ciparse{r} — CI Log Error Extractor\n")

    # Summary
    lines.append(f"  Format: {result.format.value}")
    lines.append(f"  Lines:  {result.total_lines}")
    lines.append(f"  Errors: {red}{len(result.errors)}{r}" if result.errors else f"  Errors: {green}0{r}")

    if result.failed_step:
        lines.append(f"  Failed: {red}{result.failed_step}{r}")
    if result.exit_code is not None:
        lines.append(f"  Exit:   {red}{result.exit_code}{r}")

    lines.append("")

    if not result.errors:
        lines.append(f"  {green}✓ No errors detected in CI log{r}\n")
        return "\n".join(lines)

    # Group by category
    by_category: dict[ErrorCategory, list[ErrorBlock]] = {}
    for e in result.errors:
        by_category.setdefault(e.category, []).append(e)

    for cat in ErrorCategory:
        if cat not in by_category:
            continue
        errors = by_category[cat]
        emoji = CATEGORY_EMOJI.get(cat, "●")
        lines.append(f"  {emoji} {b}{cat.value.upper()}{r} ({len(errors)})")
        lines.append("")

        for e in errors:
            # Summary
            summary = e.summary
            if len(summary) > 120:
                summary = summary[:117] + "..."
            lines.append(f"    {red}✖{r} {summary}")

            # File reference
            if e.file:
                loc = e.file
                if e.line_num:
                    loc += f":{e.line_num}"
                lines.append(f"      {dim}at {loc}{r}")

            # Step
            if e.step:
                lines.append(f"      {dim}step: {e.step}{r}")

            # Detail (condensed)
            if e.detail:
                for d in e.detail[:3]:
                    d_clean = d.strip()
                    if len(d_clean) > 100:
                        d_clean = d_clean[:97] + "..."
                    if d_clean:
                        lines.append(f"      {gray}│ {d_clean}{r}")

            # Suggestion
            if show_suggestions and e.suggestion:
                lines.append(f"      {cyan}💡 {e.suggestion}{r}")

            lines.append("")

    # Step summary if available
    if result.steps:
        failed = [s for s in result.steps if s.status == "fail"]
        if failed:
            lines.append(f"  {b}Failed Steps:{r}")
            for s in failed:
                exit_info = f" (exit {s.exit_code})" if s.exit_code else ""
                lines.append(f"    {red}✖{r} {s.name}{exit_info}")
            lines.append("")

    return "\n".join(lines)


def format_json_output(result: ParseResult) -> str:
    """Format parse result as JSON."""
    return json.dumps(result.to_dict(), indent=2)


def format_compact_output(result: ParseResult, use_color: bool = True) -> str:
    """One-line-per-error compact output."""
    lines = []
    red = RED if use_color else ""
    r = RESET if use_color else ""

    for e in result.errors:
        parts = [CATEGORY_EMOJI.get(e.category, "●")]
        if e.step:
            parts.append(f"[{e.step}]")
        if e.file:
            loc = e.file
            if e.line_num:
                loc += f":{e.line_num}"
            parts.append(loc)
        parts.append(f"{red}{e.summary[:120]}{r}")
        lines.append(" ".join(parts))

    return "\n".join(lines) if lines else "No errors found."


# ── Main ──────────────────────────────────────────────────────────────────────

def parse(text: str, fmt: Optional[LogFormat] = None) -> ParseResult:
    """Parse CI log text and extract errors."""
    lines = text.split("\n")

    if fmt is None:
        fmt = detect_format(lines)

    if fmt == LogFormat.GITHUB:
        return parse_github_actions(lines)
    elif fmt == LogFormat.GITLAB:
        return parse_gitlab_ci(lines)
    else:
        return parse_generic(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ciparse",
        description="CI/CD Log Error Extractor — cut through noise, find what failed",
    )
    parser.add_argument(
        "file",
        nargs="?",
        help="Log file to parse (default: stdin)",
    )
    parser.add_argument("--format", "-f", choices=["github", "gitlab", "generic"],
                       help="Force log format (default: auto-detect)")
    parser.add_argument("--json", action="store_true", help="JSON output")
    parser.add_argument("--compact", "-c", action="store_true", help="One-line-per-error output")
    parser.add_argument("--suggest", "-s", action="store_true", help="Show fix suggestions")
    parser.add_argument("--check", action="store_true",
                       help="CI mode: exit 1 if errors found")
    parser.add_argument("--no-color", action="store_true", help="Disable color output")
    parser.add_argument("--version", action="version", version=f"ciparse {__version__}")

    args = parser.parse_args(argv)

    # Read input
    if args.file:
        path = Path(args.file)
        if not path.is_file():
            print(f"Error: {args.file} not found", file=sys.stderr)
            return 2
        text = path.read_text(encoding="utf-8", errors="replace")
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        print("Usage: ciparse <logfile>  or  command | ciparse", file=sys.stderr)
        print("       ciparse --help  for all options", file=sys.stderr)
        return 2

    # Parse
    fmt = None
    if args.format:
        fmt = LogFormat(args.format)

    result = parse(text, fmt)

    # Output
    use_color = not args.no_color and sys.stdout.isatty() and not args.json

    if args.json:
        print(format_json_output(result))
    elif args.compact:
        print(format_compact_output(result, use_color=use_color))
    else:
        print(format_text_output(result, show_suggestions=args.suggest, use_color=use_color))

    # CI mode
    if args.check and result.errors:
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
