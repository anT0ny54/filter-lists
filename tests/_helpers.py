"""Shared test helpers (loaders, validate.main() runner, merge tmp-root fixture)."""
import re
import subprocess
import contextlib
import importlib.util
import io
import sys
import tempfile
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))


def load_script(filename: str, module_name: str):
    """Load scripts/<filename> as a fresh module named `module_name`."""
    spec = importlib.util.spec_from_file_location(module_name, SCRIPTS / filename)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def run_validate(validate_module, path):
    """Invoke validate.main() on `path`; return (exit_code, captured_stdout)."""
    buffer = io.StringIO()
    old_argv = sys.argv
    sys.argv = ["validate.py", str(path)]
    try:
        with contextlib.redirect_stdout(buffer):
            code = validate_module.main()
    finally:
        sys.argv = old_argv
    return code, buffer.getvalue()


def setup_merge_root(testcase, merge_module, sources_yaml: str) -> Path:
    """Point merge's module-level paths at a throwaway root and seed it.

    Writes sources.yaml / policies.yaml / custom-rules.txt and registers
    cleanup on `testcase`. Returns the root path.
    """
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    testcase.tmp = tmp
    root = Path(tmp.name)
    merge_module.ROOT = root
    merge_module.CUSTOM_RULES = root / "custom-rules.txt"
    merge_module.OUTPUT = root / "filters.txt"
    merge_module.REPORT = root / "reports" / "latest.json"
    merge_module.HISTORY_DIR = root / "reports" / "history"
    merge_module.BASELINE_FILE = root / "reports" / "baseline.json"
    merge_module.SOURCES_TXT = root / "sources.txt"
    (root / "reports").mkdir(parents=True)
    (root / "sources.yaml").write_text(sources_yaml, encoding="utf-8")
    (root / "policies.yaml").write_text("limits: {}\n", encoding="utf-8")
    merge_module.CUSTOM_RULES.write_text("||custom.example^\n", encoding="utf-8")
    return root


def setup_config_root(testcase, config_module, *, sources_yaml=None, policies_yaml=None):
    """Point config's registry paths at a throwaway root and seed it.

    Centralizes the temp-dir + sources.yaml/policies.yaml +
    patch(SOURCE_REGISTRY/POLICY_FILE) + load_config() pattern repeated
    across many test files. Returns the root path; the real registry paths
    are restored after the test.
    """
    saved_registry = config_module.SOURCE_REGISTRY
    saved_policy = config_module.POLICY_FILE
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    testcase.addCleanup(setattr, config_module, "SOURCE_REGISTRY", saved_registry)
    testcase.addCleanup(setattr, config_module, "POLICY_FILE", saved_policy)
    root = Path(tmp.name)
    config_module.SOURCE_REGISTRY = root / "sources.yaml"
    config_module.POLICY_FILE = root / "policies.yaml"
    (root / "sources.yaml").write_text(
        sources_yaml if sources_yaml is not None else
        "sources:\n  - name: a\n    url: https://a.test/l.txt\n", encoding="utf-8")
    (root / "policies.yaml").write_text(
        policies_yaml if policies_yaml is not None else "limits: {}\n", encoding="utf-8")
    return root


def curl_stream_limits_available() -> bool:
    """True when the installed curl supports safe unknown-length size limits."""
    try:
        proc = subprocess.run(
            ["curl", "--version"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=5,
        )
        match = re.match(r"^curl\s+(\d+)\.(\d+)\.(\d+)", proc.stdout or "")
        return bool(match) and tuple(int(part) for part in match.groups()) >= (8, 4, 0)
    except Exception:
        return False


def signed_list_lines(rules, *, extra_headers=(), body_before=(), total=None,
                      build_id=None, version_hash=None):
    """Return filters.txt-shaped lines whose Build-ID matches the active configuration.

    Mirrors the formula validate.py recomputes: the Build-ID covers the config
    fingerprint and the sorted unique normalized rules. Pass `build_id` or
    `version_hash` to produce a deliberately wrong header for negative tests,
    `extra_headers` to duplicate a header, and `body_before` to insert lines
    between the header block and the rules.
    """
    from config import BUILDER_VERSION, build_identity, config_fingerprint, load_config, source_manifest_sha256
    from normalize import normalize_rule, rule_sort_key

    config = load_config()
    if build_id is None:
        unique = sorted({normalize_rule(rule) for rule in rules}, key=rule_sort_key)
        build_id = build_identity(config_fingerprint(config), unique)
    if version_hash is None:
        version_hash = build_id[:12]
    if total is None:
        total = len(rules)
    return [
        "! Title: Test",
        f"! Version: v{BUILDER_VERSION}-{version_hash}",
        f"! Build-ID: {build_id}",
        *extra_headers,
        f"! Source manifest SHA-256: {source_manifest_sha256(config)}",
        f"! Total rules: {total}",
        "!",
        *body_before,
        *rules,
    ]
