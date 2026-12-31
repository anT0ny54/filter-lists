#!/usr/bin/env python3
"""Canonicalization and strict ABP validation.

Behavior here is the compatibility baseline for the whole build. Keep any
behavior change covered by regression tests before changing this module.
"""
from __future__ import annotations

import re
from config import load_policy_limits, load_rule_policy
from parser import COSMETIC_MARKERS, COSMETIC_RE, _classify_cleaned, classify, clean_line
from policy import (
    EXCEPTION_ONLY_OPTIONS, INVERSE_OPTIONS, REWRITE_RESOURCES,
    SIMPLE_OPTIONS, TYPE_OPTIONS, VALUE_OPTIONS,
)


def rule_sort_key(rule: str) -> tuple[str, str]:
    """Deterministic output order: case-insensitive, ties broken by raw text.

    Shared by merge.py (writing), validate.py (checking order and recomputing
    the Build-ID) and the benchmark, so the three can never drift apart.
    """
    return (rule.casefold(), rule)


def default_max_rule_length() -> int:
    """Policy rule-length limit, resolved lazily.

    This used to be evaluated at import time, so a malformed policies.yaml made
    `import normalize` (and therefore `merge.py`) crash with a raw traceback
    before the builder's clean "[ERROR] Configuration" handling could run.
    """
    return load_policy_limits()[0]


# Shared control-character gate (network patterns, options, cosmetic bodies).
# U+FEFF (byte-order mark) is rejected anywhere in a rule: a leading BOM is
# stripped by clean_line(), so one that remains is an invisible copy-paste
# artifact that would make the rule silently match nothing.
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufeff]")
# Regex filters may contain ordinary whitespace, but raw control characters
# (including TAB) are never valid in the ABP regex payload.
REGEX_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\ufeff]")
# The TLD may be alphabetic or an IDN A-label (`xn--p1ai`); the latter was
# previously rejected, silently dropping rules for internationalized TLDs.
DOMAIN_RE = re.compile(
    r"^~?(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+"
    r"(?:[A-Za-z]{2,63}|xn--[A-Za-z0-9-]{1,59}[A-Za-z0-9])$"
)
SITEKEY_RE = re.compile(r"^[A-Za-z0-9+/._-]+={0,2}$")
# uBlock Origin / AdGuard procedural and style-injection operators. They are not
# ABP syntax, so `reject_ubo_procedural` must cover them and not just `+js(`.
UBO_PROCEDURAL_RE = re.compile(
    r"\+js\(|:(?:style|remove|upward|nth-ancestor|matches-css(?:-before|-after)?"
    r"|matches-path|matches-media|matches-attr|matches-property|min-text-length"
    r"|watch-attr|others|remove-attr|remove-class)\(",
    re.I,
)
ALLOWED_COSMETIC_SEPARATORS = frozenset({"##", "#@#", "#?#", "#$#", "#@$#"})
# Separators governed by the extended-CSS and snippet policy switches. `#?@#`
# is included so that `allow_extended_css` covers it when it is enabled.
EXTENDED_CSS_SEPARATORS = frozenset({"#?#", "#?@#"})
SNIPPET_SEPARATORS = frozenset({"#$#", "#@$#"})
# AdGuard/uBO-only separators. `#?@#` is excluded: it is governed by the
# reject_ubo_extended_exceptions policy switch, not by this set.
ENGINE_ONLY_SEPARATORS = frozenset(
    sep for sep in COSMETIC_MARKERS
    if sep not in ALLOWED_COSMETIC_SEPARATORS and sep != "#?@#"
)
# Option names that take no `=value`. Precomputed: the option loops run once
# per option of every network rule, and the union used to be rebuilt each time.
PLAIN_OPTION_NAMES = frozenset(TYPE_OPTIONS | EXCEPTION_ONLY_OPTIONS | SIMPLE_OPTIONS)
# Precompiled: these run once per input line (hundreds of thousands per build).
WHITESPACE_RE = re.compile(r"\s")
# ABP extended pseudo-classes that are only evaluated under the `#?#` separator.
# Plain `##`/`#@#` hand them to the browser's CSS engine, which does not know
# them, so the selector is silently dead. `:has()` is native CSS and stays valid.
EXTENDED_ONLY_PSEUDO_RE = re.compile(r":(?:-abp-(?:has|contains|properties)|has-text|xpath)\(", re.I)
# ABP inline `{ property: value }` blocks are defined only for element hiding
# (`##`) and extended CSS (`#?#`). Attaching one to an exception or a snippet
# has no ABP meaning, so such a rule is rejected instead of being emitted.
INLINE_STYLE_SEPARATORS = frozenset({"##", "#?#"})
CSS_PROPERTY_RE = re.compile(r"[A-Za-z_-][A-Za-z0-9_-]*")
# ABP option-list grammar, used only to locate the option section of a rule
# that starts with a regex body (see split_options).
OPTION_LIST_RE = re.compile(r"^~?[A-Za-z0-9_-]+(?:=[^,]*)?(?:,~?[A-Za-z0-9_-]+(?:=[^,]*)?)*$")
# Options that ABP restricts to custom filters or vetted lists. They are only
# honoured for sources marked `trusted_abp_features: true`.
RESTRICTED_OPTIONS = frozenset({"header", "addheader"})

ABP_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
ABP_ADDHEADER_NAME_RE = re.compile(r"^(?:x-[!#$%&'*+.^_`|~0-9A-Za-z-]+|set-cookie)$", re.I)
# ABP refuses these names even though they otherwise satisfy its `x-*` rule.
ABP_FORBIDDEN_ADDHEADER_NAMES = frozenset({
    "x-content-type-options",
    "x-download-options",
    "x-frame-options",
    "x-permitted-cross-domain-policies",
    "x-powered-by",
    "x-xss-protection",
})
ABP_PRINTABLE_ASCII_RE = re.compile(r"^[\x20-\x7e]*$")
ABP_CSS_VALUE_RE = re.compile(
    r"^(?:#(?:[0-9a-f]{3}|[0-9a-f]{4}|[0-9a-f]{6}|[0-9a-f]{8})|[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:e[+-]?\d+)?"
    r"(?:cm|mm|q|in|pc|pt|px|em|ex|ch|rem|lh|rlh|vw|vh|vmin|vmax|vb|vi|"
    r"svw|svh|lvw|lvh|dvw|dvh|%|fr)?|inherit|initial|none|revert|revert-layer|"
    r"unset|currentcolor|absolute|all|auto|block|both|clip|collapse|contain|"
    r"dashed|default|dotted|double|element|fit-content|fixed|flex|flow-root|"
    r"flow|grid|groove|hidden|inline-block|inline-flex|inline-grid|inline-table|"
    r"inline|inset|left|list-item|max-content|min-content|outset|pointer|relative|"
    r"ridge|right|ruby|scroll|solid|static|sticky|table-row|table|text|thin|"
    r"transparent|true|visible)$", re.I
)


def valid_regex_filter(pattern: str) -> bool:
    """Validate the ABP regex envelope without interpreting regex semantics.

    ABP regex filters are delimited by the first/last unescaped slash. The
    payload is intentionally not compiled with Python's regex engine because
    ABP engines use JavaScript-compatible regex semantics and Python would
    reject some valid ABP expressions.
    """
    if len(pattern) < 2 or not pattern.startswith("/"):
        return False
    escaped = False
    last = -1
    for i in range(1, len(pattern)):
        ch = pattern[i]
        if ch == "\\" and not escaped:
            escaped = True
            continue
        if ch == "/" and not escaped:
            last = i
        escaped = False
    if last != len(pattern) - 1 or last <= 1:
        return False
    payload = pattern[1:-1]
    return not REGEX_CONTROL_RE.search(payload)


def has_unescaped_dollar(value: str) -> bool:
    """Return whether ``value`` contains a dollar not escaped by a backslash.

    ABP uses an unescaped ``$`` to begin a network-filter option list. Once
    ``split_options`` has isolated that list, another unescaped dollar in the
    remaining pattern is malformed unless the whole pattern is a slash-delimited
    regular expression (where ``$`` is a normal end-of-line anchor).
    """
    escaped = False
    for char in value:
        if char == "\\" and not escaped:
            escaped = True
            continue
        if char == "$" and not escaped:
            return True
        escaped = False
    return False


def valid_network_pattern(pattern: str) -> bool:
    """Conservative ABP network-filter grammar gate."""
    if not pattern or CONTROL_RE.search(pattern):
        return False
    # ABP treats a filter as a regular expression only when it both starts and
    # ends with `/`. A leading `/` alone is an ordinary path pattern such as
    # `/ads/banner.gif` or `/adframe.`; those were previously run through the
    # regex-envelope check and wrongly rejected. A lone `/` is too broad to be
    # a meaningful rule and stays rejected.
    if pattern.startswith("/"):
        # A lone "/" also ends with "/" and is rejected by valid_regex_filter.
        if pattern.endswith("/"):
            return valid_regex_filter(pattern)
    if WHITESPACE_RE.search(pattern):
        return False
    # ABP allows an unescaped `|` only as a start/end anchor (`|` or `||` at
    # the beginning, `|` at the end). Escaped pipes are literal pattern data.
    # Most patterns contain no pipe at all; the per-character scan below is
    # only needed when one is present (an empty result is trivially valid).
    if "|" in pattern:
        unescaped_pipes: list[int] = []
        escaped = False
        for index, char in enumerate(pattern):
            if char == "|" and not escaped:
                unescaped_pipes.append(index)
            escaped = char == "\\" and not escaped
        allowed_pipes: set[int] = set()
        if pattern.startswith("||"):
            allowed_pipes.update((0, 1))
        elif pattern.startswith("|"):
            allowed_pipes.add(0)
        if pattern.endswith("|"):
            allowed_pipes.add(len(pattern) - 1)
        if any(index not in allowed_pipes for index in unescaped_pipes):
            return False
    # An exception marker is parsed outside this function. No bare @@ here.
    if pattern.startswith("@@"):
        return False
    # A caret is an ABP separator token; it may occur anywhere in a pattern.
    # Empty patterns and whitespace/control characters are the only universal
    # lexical exclusions at this stage.
    return True


def _option_split_inside_trailing_slash(rule: str, candidates: list[int], pattern_start: int) -> int | None:
    for candidate in reversed(candidates):
        if candidate <= pattern_start:
            continue
        if valid_regex_filter(rule[pattern_start:candidate]) and OPTION_LIST_RE.match(rule[candidate + 1:]):
            return candidate
    return None


def is_overbroad_pattern(pattern_body: str, options: list[str]) -> bool:
    """True for an option-less pattern made only of `*`, `|` and `^`.

    Such a rule (`*`, `||`, `^`, `|^`, `@@*`, ...) has no literal content, so it
    would block (or, as an exception, allow) essentially every request. A lone
    `/` was already rejected for the same reason; with options (`*$script,
    domain=a.com`) the rule is scoped and stays valid.
    """
    return not options and not pattern_body.strip("*|^")


def cosmetic_separator(line: str, classification=None) -> str | None:
    """Separator of a cosmetic rule as the parser sees it (leftmost marker), else None.

    Substring tests such as `"#$#" in line` also match marker text inside a CSS
    attribute (`div[data-x="#$#"]`), so feature checks must use the separator.
    A `classification` that already carries it (from classify) avoids a rescan.
    """
    if classification is not None and classification.separator is not None:
        return classification.separator
    match = COSMETIC_RE.search(line)
    return match.group() if match else None


def uses_restricted_abp_feature(line: str, classification=None, parsed=None) -> bool:
    """True if `line` needs a source trusted for ABP security-sensitive features.

    The check used to match `$header=` / `$addheader=` anywhere in the raw
    line, so `||x^$script,header=...` slipped through untrusted sources while
    cosmetic selectors merely mentioning that text were mislabelled as
    restricted. Options are located with the real option parser, which is the
    single authority for both cases.

    Comments, directives and blank lines never carry a feature, even when the
    text mentions `$header=` or `#$#`; flagging them mislabelled ordinary
    comments as `abp-security-restricted-feature` in untrusted sources.
    `classification` lets callers reuse a classification they already hold, and
    `parsed` (a `split_options` result) avoids re-parsing options.
    """
    kind = (classification or classify(line)).kind
    if kind in {"comment", "directive"}:
        return False
    if kind == "cosmetic":
        return cosmetic_separator(line, classification) == "#$#"
    if kind != "network" or "$" not in line:
        return False
    _, options = parsed if parsed is not None else split_options(line)
    return any(option.split("=", 1)[0].casefold() in RESTRICTED_OPTIONS for option in options)


def split_options(rule: str) -> tuple[str, list[str]]:
    if "$" not in rule:
        return rule, []
    positions = []
    if "\\" not in rule:
        # Without a backslash no `$` can be escaped, so every dollar counts.
        # str.find keeps this scan in C instead of a per-character loop.
        index = rule.find("$")
        while index != -1:
            positions.append(index)
            index = rule.find("$", index + 1)
    else:
        escaped = False
        for i, char in enumerate(rule):
            if char == "\\" and not escaped:
                escaped = True
                continue
            if char == "$" and not escaped:
                positions.append(i)
            escaped = False
    if not positions:
        return rule, []
    pattern_start = 2 if rule.startswith("@@/") else 0
    pos = positions[-1]
    if rule.startswith("/", pattern_start):
        last_slash = rule.rfind("/")
        if last_slash > pos:
            # The final `$` sits inside a trailing `/.../`. That is normally a
            # regex body (`/foo$/`), but an option value may itself end in `/`
            # (`/re/$script,header=etag:/^W\\/x$/`). Treating that as one big
            # regex skipped all option validation, so look for an earlier `$`
            # that closes a valid regex envelope and opens a valid option list.
            pos = _option_split_inside_trailing_slash(rule, positions, pattern_start)
            if pos is None:
                return rule, []
    option_text = rule[pos + 1:]
    if not option_text:
        return rule, []
    options = option_text.split(",")
    # Whitespace around option tokens is not part of the canonical ABP option
    # grammar. CSP values may contain spaces, so whitespace checks are applied
    # to token boundaries here and to option names later.
    if any(not x or x != x.strip() for x in options):
        return rule, []
    return rule[:pos], options


def valid_domain_list(value: str) -> bool:
    return all(DOMAIN_RE.fullmatch(x) for x in value.split("|"))


def valid_sitekeys(value: str) -> bool:
    return all(x and SITEKEY_RE.fullmatch(x) for x in value.split("|"))


def valid_csp(value: str) -> bool:
    return bool(value.strip()) and not CONTROL_RE.search(value)


def valid_rewrite(value: str) -> bool:
    return value.startswith("abp-resource:") and value.removeprefix("abp-resource:") in REWRITE_RESOURCES


def valid_header(value: str) -> bool:
    if not value or CONTROL_RE.search(value):
        return False
    if "=" in value:
        name, content = value.split("=", 1)
    else:
        name, content = value, ""
    if not ABP_HEADER_NAME_RE.fullmatch(name):
        return False
    if content.startswith("/") and content.endswith("/") and len(content) > 1:
        # ABP reserves regex header-content syntax for future use.
        return False
    # A literal comma must be represented by ABP's \x2c escape.
    if "," in content:
        return False
    return not any(ord(ch) < 0x20 or ord(ch) > 0x7e for ch in content)


def valid_addheader(value: str) -> bool:
    parts = value.split(":", 2)
    if len(parts) == 2:
        header, content = parts
        kind = "response"
    elif len(parts) == 3:
        kind, header, content = parts
    else:
        return False
    if (
        kind not in {"request", "response"}
        or not ABP_ADDHEADER_NAME_RE.fullmatch(header)
        or header.casefold() in ABP_FORBIDDEN_ADDHEADER_NAMES
    ):
        return False
    if not ABP_PRINTABLE_ASCII_RE.fullmatch(content):
        return False
    return True


def valid_inline_style(body: str, allow_remove: bool = True) -> bool:
    # ABP inline styles are a selector followed by a single declaration block.
    # The property/value grammar is intentionally security-restricted to ABP's
    # documented allowlist; custom properties and arbitrary CSS are rejected.
    # `remove: true` is honoured only when `allow_remove` (policy switch
    # `allow_abp_remove_action`) is set, wherever it appears in the block.
    if "{" not in body or not body.endswith("}"):
        return False
    selector, declarations = body.rsplit("{", 1)
    # The body may contain exactly one opening and closing brace, which frame
    # the declaration block. Without this check, a malformed rule like
    # `div { color: red } { display: none }` passes by treating the first block
    # as part of the selector.
    if any(brace in selector or brace in declarations[:-1] for brace in ("{", "}")):
        return False
    if not selector.strip():
        return False
    declarations = declarations[:-1].strip()
    if not declarations:
        return False
    declaration_count = 0
    for declaration in declarations.split(";"):
        declaration = declaration.strip()
        if not declaration:
            continue
        if ":" not in declaration:
            return False
        name, value = declaration.split(":", 1)
        name = name.strip()
        value = value.strip()
        if not name or name.startswith("--") or not CSS_PROPERTY_RE.fullmatch(name):
            return False
        declaration_count += 1
        if name.lower() == "remove":
            if not allow_remove or value.lower() != "true":
                return False
            continue
        if not ABP_CSS_VALUE_RE.fullmatch(value):
            return False
    return declaration_count > 0


def has_inline_style(body: str) -> bool:
    """ABP inline styles are a selector followed by one trailing `{...}` block."""
    # Callers already strip cosmetic bodies, so another rstrip() is redundant.
    return "{" in body and body.endswith("}")


def valid_option(
    option: str,
    is_exception: bool,
    rule_policy: dict[str, bool] | None = None,
) -> bool:
    policy = load_rule_policy() if rule_policy is None else rule_policy
    if not option or CONTROL_RE.search(option):
        return False
    if "=" not in option:
        low = option.lower()
        if low in EXCEPTION_ONLY_OPTIONS:
            return is_exception
        if low.startswith("~") and low[1:] in EXCEPTION_ONLY_OPTIONS:
            return False
        if low in TYPE_OPTIONS or low in INVERSE_OPTIONS or low in SIMPLE_OPTIONS:
            return True
        return not policy["reject_unknown_options"]
    name, value = option.split("=", 1)
    if not name or name != name.strip() or any(char.isspace() for char in name):
        return False
    # `~` negates a request type or a flag only; a value option (`~domain=`,
    # `~csp=`) has no ABP meaning. Reject it here so the reject_unknown_options
    # switch can never let it through as an unknown name.
    if name.startswith("~"):
        return False
    name = name.lower()
    if not value:
        return False
    if name in RESTRICTED_OPTIONS and is_exception:
        return False
    if name == "header" and not policy["allow_abp_header"]:
        return False
    if name == "addheader" and not policy["allow_abp_addheader"]:
        return False
    if name not in VALUE_OPTIONS:
        return not policy["reject_unknown_options"]
    if name == "domain":
        return valid_domain_list(value)
    if name == "sitekey":
        return valid_sitekeys(value)
    if name == "csp":
        return valid_csp(value)
    if name == "rewrite":
        return valid_rewrite(value)
    if name == "header":
        return valid_header(value)
    if name == "addheader":
        return valid_addheader(value)
    return False


# Names that accept a `~` inverse. `match-case` is a plain flag with no inverse, so
# `~match-case` is an unknown option, not a context error. Exception-only names are
# included so that `~document` keeps its specific context reason.
NEGATABLE_OPTION_NAMES = frozenset(TYPE_OPTIONS | EXCEPTION_ONLY_OPTIONS | {"third-party"})


def _is_unknown_option(option: str, policy: dict[str, bool]) -> bool:
    """True when `option` names nothing ABP defines and unknown options are rejected."""
    option_name = option.split("=", 1)[0].casefold()
    if "=" in option:
        allowed = VALUE_OPTIONS
    elif option_name.startswith("~"):
        allowed = NEGATABLE_OPTION_NAMES
    else:
        allowed = PLAIN_OPTION_NAMES
    bare_name = option_name[1:] if option_name.startswith("~") else option_name
    return bare_name not in allowed and policy["reject_unknown_options"]


def _option_list_reason(options: list[str], is_exception: bool, policy: dict[str, bool]) -> str | None:
    """First rejection reason in an option list, or None if all options validate.

    Used for rules whose pattern is empty (options only), where the option
    list is the only thing left to explain.
    """
    for option in options:
        if _is_unknown_option(option, policy):
            return "unknown-option"
        if not valid_option(option, is_exception, policy):
            return "invalid-option-value" if "=" in option else "context-invalid-option"
    return None


def _normalize_network_with_reason(rule: str, policy: dict[str, bool], parsed=None) -> tuple[str | None, str | None]:
    """Normalize `rule`, returning ``(rule, None)`` or ``(None, reason)``.

    The reason strings mirror ``_rejection_reason()``'s network branch exactly
    (same check order: malformed delimiter -> overbroad -> option list ->
    pattern shape), so the
    rejection hot path — thousands of rejects per source — no longer
    re-validates a rejected rule a second time just to explain it.
    """
    is_exception = rule.startswith("@@")
    pattern, options = parsed if parsed is not None else split_options(rule)
    pattern_body = pattern[2:] if pattern.startswith("@@") else pattern
    # An unescaped dollar belongs to the option delimiter, not arbitrary
    # network-pattern text. split_options() deliberately returns the original
    # input when it sees an empty/malformed option token; without this check,
    # that fallback let malformed delimiters pass as literal URL patterns. A
    # complete regex is the exception because `$` is a valid regex anchor.
    if (
        "$" in pattern_body
        and has_unescaped_dollar(pattern_body)
        and not valid_regex_filter(pattern_body)
    ):
        reason = (
            "invalid-network-rule"
            if _has_unescaped_terminal_dollar(pattern_body)
            else "invalid-option-or-network-rule"
        )
        return None, reason
    if is_overbroad_pattern(pattern_body, options):
        return None, "overbroad-pattern"
    if not pattern_body:
        if options:
            reason = _option_list_reason(options, is_exception, policy)
            if reason is not None:
                return None, reason
        return None, "invalid-option-or-network-rule"
    if not valid_network_pattern(pattern_body):
        return None, ("invalid-option-or-network-rule" if "$" in rule else "invalid-network-rule")
    if not options:
        return pattern, None
    normalized: list[str] = []
    # Cheap substring pre-check avoids scanning every option for the common case.
    has_addheader = "addheader" in rule.casefold() and any(
        option.split("=", 1)[0].casefold() == "addheader" for option in options
    )
    for option in options:
        option_name = option.split("=", 1)[0].casefold()
        if _is_unknown_option(option, policy):
            return None, "unknown-option"
        # ABP explicitly permits $addheader rules to target top-level
        # documents with the `document` type even though ordinary `$document`
        # is exception-only. This is a narrow, documented exception to the
        # normal context rule.
        option_valid = (
            option_name == "document" and has_addheader and not is_exception
        ) or valid_option(option, is_exception, policy)
        if not option_valid:
            return None, "invalid-option-value" if "=" in option else "context-invalid-option"
        if "=" in option:
            name, value = option.split("=", 1)
            name = name.lower()
            if name == "domain":
                value = "|".join(item.lower() for item in value.split("|"))
            normalized.append(f"{name}={value}")
        elif option.startswith("~"):
            normalized.append("~" + option[1:].lower())
        else:
            normalized.append(option.lower())
    # `foo` and `~foo` are opposite forms of the same option name and cannot
    # be combined. Keep this canonical name check aligned with rejection_reason().
    option_names = [option.split("=", 1)[0].lstrip("~").lower() for option in normalized]
    if policy["reject_duplicate_options"] and len(option_names) != len(set(option_names)):
        return None, "duplicate-option"
    if any(x.startswith("rewrite=") for x in normalized):
        if "third-party" in normalized or "~third-party" in normalized:
            return None, "invalid-option-or-network-rule"
        if not (pattern_body == "*" or pattern_body.startswith("||")):
            return None, "invalid-option-or-network-rule"
        if policy["require_domain_for_rewrite"] and not any(
            x.startswith("domain=") for x in normalized
        ):
            return None, "invalid-option-or-network-rule"
    return ("@@" if is_exception else "") + pattern_body + "$" + ",".join(sorted(normalized, key=str.casefold)), None


def normalize_cosmetic(rule: str, rule_policy: dict[str, bool] | None = None, separator: str | None = None) -> str | None:
    policy = load_rule_policy() if rule_policy is None else rule_policy
    if separator is None:
        match = COSMETIC_RE.search(rule)
        if match is None:
            return None
        separator = match.group()
    # The leftmost marker's first occurrence is its match position: no marker
    # can start earlier, and the separator is one of the marker alternatives.
    pos = rule.find(separator)
    domains = rule[:pos].strip()
    body = rule[pos + len(separator):].strip()
    allowed_separators = ALLOWED_COSMETIC_SEPARATORS
    if separator == "#?@#" and not policy["reject_ubo_extended_exceptions"]:
        allowed_separators = allowed_separators | {"#?@#"}
    if separator not in allowed_separators:
        return None
    # Both extended-CSS forms and both snippet forms are governed by their
    # policy switch. `#@$#` used to bypass allow_abp_snippets, and `#?@#` used
    # to bypass allow_extended_css, when a sub-feature was otherwise enabled.
    if separator in EXTENDED_CSS_SEPARATORS and not policy["allow_extended_css"]:
        return None
    if separator in SNIPPET_SEPARATORS and not policy["allow_abp_snippets"]:
        return None
    # A snippet (`#$#`) runs code and must be scoped to domains; an exception
    # (`#@$#`) may be global.
    if separator == "#$#" and not domains:
        return None
    if not body or CONTROL_RE.search(body):
        return None
    # Any brace in a cosmetic body marks an intended `{...}` inline-style
    # block, which must be well-formed: balanced braces closing the body plus
    # the safe declaration grammar. Unbalanced braces, trailing text after
    # the block, and blocks outside the grammar are malformed style syntax —
    # not ordinary cosmetic selectors — and are rejected rather than slipping
    # past validation as cosmetic rules.
    if "{" in body or "}" in body:
        if separator not in INLINE_STYLE_SEPARATORS:
            return None
        if not has_inline_style(body):
            return None
        if not policy["allow_abp_inline_styles"]:
            return None
        if not valid_inline_style(body, policy["allow_abp_remove_action"]):
            return None
    if domains:
        items = [x.strip().lower() for x in domains.split(",")]
        if any(not x or not DOMAIN_RE.fullmatch(x) for x in items):
            return None
        domains = ",".join(sorted(set(items), key=rule_sort_key))
    # Extended CSS is deliberately domain-scoped in this strict profile.
    if separator == "#?#" and not domains:
        return None
    # :has-text() is an alias of :-abp-contains(), and :xpath() is an ABP
    # extended-CSS selector (3.13+). None of them is valid outside `#?#`; they
    # are not uBO-only constructs, so the rule is rejected for the separator.
    # Every pattern in both regexes ends in `\(`, so a body without `(` cannot
    # match either one; skipping the search is the common-case fast path.
    if "(" in body:
        if separator != "#?#" and EXTENDED_ONLY_PSEUDO_RE.search(body):
            return None
        if policy["reject_ubo_procedural"] and UBO_PROCEDURAL_RE.search(body):
            return None
    return f"{domains}{separator}{body}"


def _has_unescaped_terminal_dollar(line: str) -> bool:
    """Return whether a final `$` starts an empty option section.

    A dollar preceded by an odd-length run of backslashes is literal pattern
    data. Counting the run (rather than using ``endswith("$")``) keeps the
    terminal delimiter check consistent with ``split_options``.
    """
    if not line.endswith("$"):
        return False
    backslashes = 0
    index = len(line) - 2
    while index >= 0 and line[index] == "\\":
        backslashes += 1
        index -= 1
    return backslashes % 2 == 0


def _normalize_line(line: str, limit: int, policy: dict[str, bool], trusted_abp_features: bool):
    """Single normalization pass over an already-stripped line.

    Returns ``(rule_or_None, classification_or_None, reason_or_None)``. The
    classification is handed back so the rejection path can reuse it instead
    of re-classifying; the reason carries the exact network-rejection cause
    when normalization itself produced one, so callers need not re-validate.
    """
    if not line or len(line) > limit:
        return None, None, None
    classification = _classify_cleaned(line)
    # Parse the option section once; the trust gate and the network normalizer
    # both need it, and it is only meaningful for network rules.
    parsed = split_options(line) if classification.kind == "network" and "$" in line else None
    if not trusted_abp_features and uses_restricted_abp_feature(line, classification, parsed):
        return None, classification, None
    if classification.kind in {"comment", "directive", "invalid"}:
        return None, classification, None
    if classification.kind == "network" and not policy["allow_network_filters"]:
        return None, classification, None
    if classification.kind == "cosmetic" and not policy["allow_abp_cosmetic"]:
        return None, classification, None
    if classification.kind == "cosmetic":
        return normalize_cosmetic(line, policy, classification.separator), classification, None
    # A terminal, unescaped `$` is an empty option section, not a valid pattern.
    # `_normalize_network_with_reason` already rejects it (its first check fires
    # on that `$`), so no separate terminal-dollar branch is needed here.
    normalized, reason = _normalize_network_with_reason(line, policy, parsed)
    return normalized, classification, reason


def _prepare(raw: str, max_rule_length: int | None, rule_policy: dict[str, bool] | None):
    """Clean one raw line and resolve the length limit and policy once.

    Shared by every public entry point so cleaning and policy resolution
    cannot drift between normalize_rule, normalize_rule_with_reason and
    rejection_reason.
    """
    line = clean_line(raw)
    limit = default_max_rule_length() if max_rule_length is None else max_rule_length
    policy = load_rule_policy() if rule_policy is None else rule_policy
    return line, limit, policy


def normalize_rule(
    raw: str,
    *,
    max_rule_length: int | None = None,
    trusted_abp_features: bool = True,
    rule_policy: dict[str, bool] | None = None,
) -> str | None:
    line, limit, policy = _prepare(raw, max_rule_length, rule_policy)
    return _normalize_line(line, limit, policy, trusted_abp_features)[0]


def normalize_rule_with_reason(
    raw: str,
    *,
    max_rule_length: int | None = None,
    trusted_abp_features: bool = True,
    rule_policy: dict[str, bool] | None = None,
) -> tuple[str | None, str | None]:
    """Normalize `raw` and, on rejection, explain why, in one pass.

    Returns ``(rule, None)`` when accepted and ``(None, reason)`` otherwise.
    The policy, length limit and classification are resolved once and shared
    between normalization and the rejection reason.
    """
    line, limit, policy = _prepare(raw, max_rule_length, rule_policy)
    rule, classification, reason = _normalize_line(line, limit, policy, trusted_abp_features)
    if rule is not None:
        return rule, None
    # Network rejections already carry their exact reason from the
    # normalizer; everything else (policy gates, cosmetic rejections, ...)
    # goes through the full explainer as before.
    if reason is not None:
        return None, reason
    return None, _rejection_reason(line, limit, policy, trusted_abp_features, classification)


def rejection_reason(
    raw: str,
    *,
    max_rule_length: int | None = None,
    trusted_abp_features: bool = True,
    rule_policy: dict[str, bool] | None = None,
) -> str:
    line, limit, policy = _prepare(raw, max_rule_length, rule_policy)
    return _rejection_reason(line, limit, policy, trusted_abp_features, None)


def _rejection_reason(line, limit, policy, trusted_abp_features, c) -> str:
    if not line:
        return "blank"
    if c is None:
        c = _classify_cleaned(line)
    if not trusted_abp_features and uses_restricted_abp_feature(line, c):
        return "abp-security-restricted-feature"
    if c.reason:
        return c.reason
    if c.kind in {"comment", "directive"}:
        return c.kind
    if len(line) > limit:
        return "rule-too-long"
    if c.kind == "network" and not policy["allow_network_filters"]:
        return "network-filters-disabled"
    if c.kind == "cosmetic" and not policy["allow_abp_cosmetic"]:
        return "cosmetic-filters-disabled"
    if c.kind == "cosmetic" and cosmetic_separator(line, c) == "#?#" and not policy["allow_extended_css"]:
        return "extended-css-disabled"
    if c.kind == "cosmetic" and cosmetic_separator(line, c) == "#?@#" and policy["reject_ubo_extended_exceptions"]:
        return "ubo-only-syntax"
    if c.kind == "cosmetic" and cosmetic_separator(line, c) == "#?@#" and not policy["allow_extended_css"]:
        return "extended-css-disabled"
    # The procedural-operator gate only ever applies to cosmetic bodies
    # (normalize_cosmetic); a network rule containing such text is not rejected
    # for it, so it must not be explained that way either.
    if c.kind == "cosmetic" and policy["reject_ubo_procedural"] and UBO_PROCEDURAL_RE.search(line):
        return "ubo-only-syntax"
    if c.kind == "cosmetic":
        # Judge the leftmost separator, the one classify() used. A substring
        # test would also fire on marker text inside a selector body, such as
        # `example.com##div[data-x="#%#"] {`, and misreport an ordinary
        # invalid rule as engine-specific.
        separator = cosmetic_separator(line, c)
        if separator in ENGINE_ONLY_SEPARATORS:
            return "engine-specific-syntax"
        if separator == "#$#":
            if not line[:line.find("#$#")].strip():
                return "snippet-domain-required"
        if separator in SNIPPET_SEPARATORS and not policy["allow_abp_snippets"]:
            return "abp-snippets-disabled"
        if separator == "#?#" and not line[:line.find("#?#")].strip():
            return "extended-css-domain-required"
        if EXTENDED_ONLY_PSEUDO_RE.search(line) and separator != "#?#":
            return "extended-css-selector-requires-#?#"
        return "invalid-cosmetic-rule"
    # Single source of truth: the same validator the build pipeline uses, so
    # rejection_reason() can never disagree with the reason recorded in reports.
    _, reason = _normalize_network_with_reason(line, policy)
    return reason or "invalid-network-rule"
