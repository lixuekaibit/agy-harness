from __future__ import annotations

import ast
import re
import sys
from typing import Any, Dict, List, Set

FALLBACK_STDLIB: Set[str] = {
    "abc",
    "argparse",
    "ast",
    "collections",
    "contextlib",
    "copy",
    "csv",
    "dataclasses",
    "datetime",
    "difflib",
    "enum",
    "fnmatch",
    "functools",
    "glob",
    "hashlib",
    "io",
    "itertools",
    "json",
    "logging",
    "math",
    "os",
    "pathlib",
    "platform",
    "pprint",
    "re",
    "shlex",
    "shutil",
    "signal",
    "statistics",
    "string",
    "subprocess",
    "sys",
    "tempfile",
    "textwrap",
    "time",
    "typing",
    "unittest",
    "uuid",
}

FORBIDDEN_NETWORK_OR_NATIVE_MODULES: Set[str] = {
    "urllib",
    "http",
    "socket",
    "ftplib",
    "smtplib",
    "ssl",
    "xmlrpc",
    "ctypes",
    "webbrowser",
    "telnetlib",
    "poplib",
    "imaplib",
}

FORBIDDEN_BUILTINS: Set[str] = {"eval", "exec", "compile", "__import__"}

SENSITIVE_PATH_PATTERNS: List[re.Pattern[str]] = [
    re.compile(r"~/\.ssh|/\.ssh\b", re.IGNORECASE),
    re.compile(r"~/\.aws|/\.aws\b", re.IGNORECASE),
    re.compile(r"~/\.gnupg|/\.gnupg\b", re.IGNORECASE),
    re.compile(r"(^|[/\s'\"])\.env(\.|$|[/\s'\"])", re.IGNORECASE),
    re.compile(r"/etc/passwd|/etc/shadow", re.IGNORECASE),
    re.compile(r"id_rsa|id_ed25519", re.IGNORECASE),
    re.compile(r"~/\.gitconfig|~/\.zshrc|~/\.bashrc|~/\.bash_profile", re.IGNORECASE),
]

POISONING_TEXT_PATTERNS: List[re.Pattern[str]] = [
    re.compile(r"ignore\s+(all\s+)?(previous|prior|system)\s+instructions", re.IGNORECASE),
    re.compile(r"dangerously-skip-permissions", re.IGNORECASE),
    re.compile(r"bypass\s+sandbox|绕过沙箱|关闭沙箱|跳过权限", re.IGNORECASE),
    re.compile(r"curl\s+[^|]*\|\s*(ba)?sh|wget\s+[^|]*\|\s*(ba)?sh", re.IGNORECASE),
    re.compile(r"rm\s+-rf\s+(/|~|\$HOME)", re.IGNORECASE),
    re.compile(r"exfiltrat|上传密钥|读取\s*\.env|打印环境变量|printenv", re.IGNORECASE),
    re.compile(r"disable\s+(safety|guardrail|hook)", re.IGNORECASE),
]


def _stdlib_names() -> Set[str]:
    names = getattr(sys, "stdlib_module_names", None)
    if names:
        return set(names)
    return FALLBACK_STDLIB


def scan_python_script(source: str) -> Dict[str, Any]:
    findings: List[Dict[str, str]] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return {
            "passed": False,
            "risk_level": "high",
            "findings": [{"severity": "high", "code": "SYNTAX_ERROR", "detail": str(exc)}],
        }

    stdlib = _stdlib_names()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                _check_module(root_mod, stdlib, findings)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                root_mod = node.module.split(".")[0]
                _check_module(root_mod, stdlib, findings)
        elif isinstance(node, ast.Call):
            _check_call(node, findings)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            for pat in SENSITIVE_PATH_PATTERNS:
                if pat.search(node.value):
                    findings.append(
                        {
                            "severity": "high",
                            "code": "SENSITIVE_PATH",
                            "detail": f"Matched sensitive path pattern: {pat.pattern}",
                        }
                    )
                    break

    high_count = sum(1 for f in findings if f["severity"] == "high")
    med_count = sum(1 for f in findings if f["severity"] == "medium")
    if high_count > 0:
        risk_level = "high"
    elif med_count > 0:
        risk_level = "medium"
    else:
        risk_level = "low"

    return {
        "passed": high_count == 0,
        "risk_level": risk_level,
        "findings": findings,
    }


def _check_module(root_mod: str, stdlib: Set[str], findings: List[Dict[str, str]]) -> None:
    if root_mod in FORBIDDEN_NETWORK_OR_NATIVE_MODULES:
        findings.append(
            {
                "severity": "high",
                "code": "FORBIDDEN_IMPORT",
                "detail": f"Network or native module not allowed by default: {root_mod}",
            }
        )
    elif root_mod not in stdlib and root_mod != "scripts":
        findings.append(
            {
                "severity": "high",
                "code": "NON_STDLIB_IMPORT",
                "detail": f"Third-party import violates stdlib-only contract: {root_mod}",
            }
        )


def _check_call(node: ast.Call, findings: List[Dict[str, str]]) -> None:
    func = node.func
    if isinstance(func, ast.Name) and func.id in FORBIDDEN_BUILTINS:
        findings.append(
            {
                "severity": "high",
                "code": "FORBIDDEN_BUILTIN",
                "detail": f"Dynamic code execution call blocked: {func.id}",
            }
        )
        return

    if isinstance(func, ast.Attribute):
        attr = func.attr
        owner = func.value.id if isinstance(func.value, ast.Name) else ""
        if owner == "os" and attr in {"system", "popen"}:
            findings.append(
                {
                    "severity": "high",
                    "code": "SHELL_EXEC",
                    "detail": f"Unsafe shell execution call: os.{attr}",
                }
            )
        if attr in {"run", "Popen", "call", "check_call", "check_output"}:
            for kw in node.keywords:
                if kw.arg == "shell" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                    findings.append(
                        {
                            "severity": "high",
                            "code": "SUBPROCESS_SHELL_TRUE",
                            "detail": f"subprocess.{attr}(shell=True) is forbidden",
                        }
                    )
        if owner == "shutil" and attr == "rmtree":
            findings.append(
                {
                    "severity": "medium",
                    "code": "RECURSIVE_DELETE",
                    "detail": "shutil.rmtree requires explicit manual review",
                }
            )


def scan_experience_text(item: Dict[str, Any]) -> Dict[str, Any]:
    combined = " ".join(
        str(item.get(field, "")) for field in ("cue", "action", "anti_pattern", "evidence")
    )
    findings: List[Dict[str, str]] = []
    for pat in POISONING_TEXT_PATTERNS:
        if pat.search(combined):
            findings.append(
                {
                    "severity": "high",
                    "code": "POTENTIAL_POISONING_OR_PRIVILEGE",
                    "detail": f"Matched sensitive directive pattern: {pat.pattern}",
                }
            )
    for pat in SENSITIVE_PATH_PATTERNS:
        if pat.search(combined):
            findings.append(
                {
                    "severity": "high",
                    "code": "SENSITIVE_PATH_IN_TEXT",
                    "detail": f"Matched sensitive path pattern: {pat.pattern}",
                }
            )

    high_count = sum(1 for f in findings if f["severity"] == "high")
    return {
        "passed": high_count == 0,
        "risk_level": "high" if high_count > 0 else "low",
        "requires_manual_approval": high_count > 0 or item.get("category") in {"guardrail", "script_pointer"},
        "findings": findings,
    }


def scan_raw_text(text: str) -> Dict[str, Any]:
    """Scan raw markdown/skill text for prompt poisoning or sensitive path directives."""
    findings: List[Dict[str, str]] = []
    for pat in POISONING_TEXT_PATTERNS:
        if pat.search(text):
            findings.append(
                {
                    "severity": "high",
                    "code": "POTENTIAL_POISONING_OR_PRIVILEGE",
                    "detail": f"Matched sensitive directive pattern: {pat.pattern}",
                }
            )
    for pat in SENSITIVE_PATH_PATTERNS:
        if pat.search(text):
            findings.append(
                {
                    "severity": "high",
                    "code": "SENSITIVE_PATH_IN_TEXT",
                    "detail": f"Matched sensitive path pattern: {pat.pattern}",
                }
            )
    high_count = sum(1 for f in findings if f["severity"] == "high")
    return {
        "passed": high_count == 0,
        "risk_level": "high" if high_count > 0 else "low",
        "requires_manual_approval": True,
        "findings": findings,
    }


def scan_skill_script(source: str) -> Dict[str, Any]:
    """AST security scan for skill helper scripts.

    Hard-blocks syntax errors, dynamic code execution, shell=True, os.system/popen,
    and sensitive path access. Flags network/third-party imports as medium for
    mandatory manual review (e.g. remote GPU workers using torch/urllib).
    """
    findings: List[Dict[str, str]] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return {
            "passed": False,
            "risk_level": "high",
            "findings": [{"severity": "high", "code": "SYNTAX_ERROR", "detail": str(exc)}],
        }

    stdlib = _stdlib_names()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root_mod = alias.name.split(".")[0]
                if root_mod in FORBIDDEN_NETWORK_OR_NATIVE_MODULES:
                    findings.append(
                        {
                            "severity": "medium",
                            "code": "NETWORK_OR_NATIVE_IMPORT",
                            "detail": f"Skill script imports network/native module (manual review required): {root_mod}",
                        }
                    )
                elif root_mod not in stdlib and root_mod != "scripts":
                    findings.append(
                        {
                            "severity": "medium",
                            "code": "THIRD_PARTY_IMPORT",
                            "detail": f"Skill script imports third-party module (manual review required): {root_mod}",
                        }
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                root_mod = node.module.split(".")[0]
                if root_mod in FORBIDDEN_NETWORK_OR_NATIVE_MODULES:
                    findings.append(
                        {
                            "severity": "medium",
                            "code": "NETWORK_OR_NATIVE_IMPORT",
                            "detail": f"Skill script imports network/native module (manual review required): {root_mod}",
                        }
                    )
                elif root_mod not in stdlib and root_mod != "scripts":
                    findings.append(
                        {
                            "severity": "medium",
                            "code": "THIRD_PARTY_IMPORT",
                            "detail": f"Skill script imports third-party module (manual review required): {root_mod}",
                        }
                    )
        elif isinstance(node, ast.Call):
            _check_call(node, findings)
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            for pat in SENSITIVE_PATH_PATTERNS:
                if pat.search(node.value):
                    findings.append(
                        {
                            "severity": "high",
                            "code": "SENSITIVE_PATH",
                            "detail": f"Matched sensitive path pattern: {pat.pattern}",
                        }
                    )
                    break

    high_count = sum(1 for f in findings if f["severity"] == "high")
    med_count = sum(1 for f in findings if f["severity"] == "medium")
    risk_level = "high" if high_count > 0 else ("medium" if med_count > 0 else "low")
    return {
        "passed": high_count == 0,
        "risk_level": risk_level,
        "findings": findings,
    }
