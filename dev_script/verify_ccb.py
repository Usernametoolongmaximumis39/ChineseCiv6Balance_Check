#!/usr/bin/env python3
"""Static verification for CCB (ChineseCiv6Balance).

Checks modinfo integrity, localization conventions, SQL syntax (statement by
statement) and a few high-confidence Lua invariants. Exit 0 when all required
checks pass.

Usage:
    python3 dev_script/verify_ccb.py            # run from anywhere
    python3 dev_script/verify_ccb.py --strict   # turn LoadOrder warnings into errors

Optional environment:
    CIV6_GAME_DIR   path to "Sid Meier's Civilization VI" (Steam common dir).
                    When set, LOC_ keys referenced by CCB source are compared
                    against the base-game text and every CCB-defined key must
                    exist in lang/english.xml AND lang/chinese.xml. Without it,
                    only keys with a LOC_BBG_/LOC_CCB_ prefix are checked.
"""

from __future__ import annotations

import glob
import os
import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODINFO = ROOT / "CCB.modinfo"
STRICT = "--strict" in sys.argv

# Criteria that cannot be active together (WIP / Release Expanded mods).
EXCLUSIVE_CRITERIA_PAIRS = {
    frozenset({"BBGExpanded_WIP", "BBGExpanded_Release"}),
}

# Action types where identical LoadOrder is meaningless (VFS registration or
# different UI contexts) and must never be reported as a collision.
ORDER_INSENSITIVE_ACTIONS = {"ImportFiles", "UpdateIcons", "UpdateArt", "UpdateColors", "UpdateText"}

# Source dirs that depend on an *external* mod for their LOC keys
# (BBG Expanded mod, CCB Map / BBM). Missing keys referenced only from here are
# reported as notices rather than errors.
EXTERNAL_DEPENDENT_DIRS = ("sql/BBG_Expanded/", "lua/BBG_Expanded/", "sql/mod_associations/", "MABC/")

# Truncated prefixes produced by Lua/SQL string concatenation; never real keys.
LOC_IGNORE_EXACT = {"LOC_LOADING_", "LOC_META_", "LOC_BBG_LOC_"}

VALID_LANGS = {"chinese.xml": "zh_Hans_CN", "english.xml": "en_US"}
KNOWN_LANG_FILES = {
    "english.xml", "chinese.xml", "japanese.xml", "french.xml", "german.xml",
    "italian.xml", "korean.xml", "polish.xml", "portuguese.xml", "russian.xml", "spanish.xml",
}

# Paths tried for auto-detecting the game install (Windows / Linux / macOS).
GAME_DIR_CANDIDATES = (
    "C:/Program Files (x86)/Steam/steamapps/common/Sid Meier's Civilization VI",
    "C:/Program Files/Steam/steamapps/common/Sid Meier's Civilization VI",
    "D:/SteamLibrary/steamapps/common/Sid Meier's Civilization VI",
    "D:/Steam/steamapps/common/Sid Meier's Civilization VI",
    "~/.steam/steam/steamapps/common/Sid Meier's Civilization VI",
)


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []
        self.notices: list[str] = []

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)

    def notice(self, msg: str) -> None:
        self.notices.append(msg)


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------

def strip_xml_comments(text: str) -> str:
    return re.sub(r"<!--.*?-->", "", text, flags=re.S)


def strip_sql_comments(text: str) -> str:
    """Remove -- line comments first, then /* */ block comments.

    Order matters: a /* inside a -- comment must not open a block.
    """
    text = re.sub(r"--[^\n]*", "", text)
    return re.sub(r"/\*.*?\*/", "", text, flags=re.S)


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8", errors="replace")


def split_sql_statements(sql: str) -> list[tuple[int, str]]:
    """Split SQL into (line, statement) tuples, honouring '...' strings.

    Comments are removed before splitting; Civ6 SQL has no BEGIN/END blocks.
    """
    out: list[tuple[int, str]] = []
    buf: list[str] = []
    in_str = False
    line = 1
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c == "\n":
            line += 1
        if in_str:
            buf.append(c)
            if c == "'":
                if i + 1 < n and sql[i + 1] == "'":   # '' escape
                    buf.append("'")
                    i += 2
                    continue
                in_str = False
        else:
            if c == "'":
                in_str = True
                buf.append(c)
            elif c == ";":
                stmt = "".join(buf).strip()
                if stmt:
                    start_line = line - stmt.count("\n")
                    out.append((start_line, stmt))
                buf = []
            else:
                buf.append(c)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        out.append((line - tail.count("\n"), tail))
    return out


# ----------------------------------------------------------------------------
# modinfo
# ----------------------------------------------------------------------------

def parse_modinfo(report: Report) -> ET.Element:
    try:
        tree = ET.parse(MODINFO)
    except ET.ParseError as exc:
        report.error(f"CCB.modinfo is not well-formed XML: {exc}")
        raise SystemExit(1)
    return tree.getroot()


def defined_criteria(root: ET.Element) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    for crit in root.findall("./ActionCriteria/Criteria"):
        cid = crit.get("id")
        if cid:
            counts[cid] += 1
    return counts


def iter_actions(root: ET.Element):
    for section_name in ("FrontEndActions", "InGameActions"):
        section = root.find(section_name)
        if section is None:
            continue
        for action in list(section):
            yield section_name, action


def action_files(action: ET.Element) -> list[str]:
    files: list[str] = []
    for tag in ("File", "LuaReplace"):
        for el in action.findall(tag):
            if el.text and el.text.strip():
                files.append(el.text.strip())
    props = action.find("Properties")
    if props is not None:
        lua = props.find("LuaReplace")
        if lua is not None and lua.text and lua.text.strip():
            files.append(lua.text.strip())
    return files


def action_context(action: ET.Element) -> str | None:
    props = action.find("Properties")
    if props is None:
        return None
    for tag in ("LuaContext", "Context"):
        el = props.find(tag)
        if el is not None and el.text and el.text.strip():
            return el.text.strip()
    return None


def check_modinfo(report: Report, root: ET.Element) -> tuple[list[str], set[str]]:
    criteria = defined_criteria(root)
    for cid, count in criteria.items():
        if count > 1:
            report.error(f"Duplicate Criteria id={cid!r} ({count} definitions)")

    files_el = root.find("Files")
    listed: list[str] = []
    if files_el is None:
        report.error("CCB.modinfo is missing a <Files> section")
    else:
        for el in files_el.findall("File"):
            if el.text and el.text.strip():
                listed.append(el.text.strip())
    listed_set = set(listed)
    if len(listed) != len(listed_set):
        seen: set[str] = set()
        for path in listed:
            if path in seen:
                report.error(f"Duplicate <Files> entry: {path}")
            seen.add(path)

    referenced: set[str] = set()
    action_ids: dict[str, list[str]] = defaultdict(list)
    load_orders: dict[tuple[str, str, str], list[tuple[str, tuple[str, ...], list[str], str | None]]] = defaultdict(list)

    for section_name, action in iter_actions(root):
        aid = action.get("id")
        if aid:
            action_ids[f"{section_name}:{aid}"].append(action.tag)
        for crit_el in action.findall("Criteria"):
            cid = (crit_el.text or "").strip()
            if not cid:
                continue
            if cid not in criteria:
                hint = ""
                if cid.lower() in {c.lower() for c in criteria}:
                    hint = " (case mismatch with a defined id)"
                report.error(f"Action {aid or action.tag} references undefined Criteria {cid!r}{hint}")
        for path in action_files(action):
            referenced.add(path)
            if path not in listed_set:
                report.error(f"Action file {path} is not listed in <Files>")
            if not (ROOT / path).exists():
                report.error(f"Action file missing on disk: {path}")

        props = action.find("Properties")
        load_order = None
        if props is not None:
            lo = props.find("LoadOrder")
            if lo is not None and lo.text and lo.text.strip():
                load_order = lo.text.strip()
        crits = tuple((c.text or "").strip() for c in action.findall("Criteria") if (c.text or "").strip())
        if load_order is not None and action.tag not in ORDER_INSENSITIVE_ACTIONS:
            load_orders[(section_name, action.tag, load_order)].append((aid or f"(no-id:{action.tag})", crits, action_files(action), action_context(action)))

    for key, tags in action_ids.items():
        if len(tags) > 1:
            report.error(f"Duplicate action id {key} ({', '.join(tags)})")

    # Same LoadOrder: the engine applies blocks in manifest order, so this is
    # deterministic. Treat as a warning (error under --strict) unless the blocks
    # are provably independent (exclusive criteria, or different UI contexts).
    for (section_name, tag, load_order), blocks in load_orders.items():
        if len(blocks) < 2:
            continue
        # collapse by UI context for ReplaceUIScript / AddUserInterfaces
        by_ctx: dict[str | None, list] = defaultdict(list)
        for b in blocks:
            by_ctx[b[3]].append(b)
        for ctx, group in by_ctx.items():
            if len(group) < 2:
                continue
            exclusive = True
            for i, item_a in enumerate(group):
                for item_b in group[i + 1:]:
                    crits_a, crits_b = item_a[1], item_b[1]
                    if not any(frozenset({a, b}) in EXCLUSIVE_CRITERIA_PAIRS for a in crits_a for b in crits_b):
                        exclusive = False
            same_file = any(set(group[i][2]) & set(group[j][2]) for i in range(len(group)) for j in range(i + 1, len(group)))
            names = ", ".join(f"{name}{list(crits)}" for name, crits, _, _ in group)
            where = f"{section_name}/{tag} LoadOrder {load_order}" + (f" [{ctx}]" if ctx else "")
            if exclusive:
                report.notice(f"Mutually exclusive {where}: {names}")
            elif same_file:
                report.warn(f"LoadOrder collision, same file in two blocks (loads twice if both criteria match): {where}: {names}")
            else:
                msg = f"LoadOrder collision {where}: {names} (engine uses manifest order)"
                (report.error if STRICT else report.warn)(msg)

    for path in listed:
        if not (ROOT / path).exists():
            report.error(f"<Files> entry missing on disk: {path}")
        if path not in referenced:
            report.warn(f"<Files> entry is not referenced by any action: {path}")

    return listed, referenced


# ----------------------------------------------------------------------------
# localization
# ----------------------------------------------------------------------------

def parse_lang(path: Path, report: Report, base_tags: set[str] | None) -> dict[str, str]:
    rel = path.relative_to(ROOT).as_posix()
    expected = VALID_LANGS.get(path.name)
    try:
        ET.parse(path)
    except ET.ParseError as exc:
        report.error(f"{rel} is not well-formed XML: {exc}")
        return {}
    if expected is None:
        return {}

    text = path.read_text(encoding="utf-8", errors="replace")
    if "\r\n" in text and text.count("\n") != text.count("\r\n"):
        report.warn(f"{rel}: mixed line endings (CRLF expected)")
    active = strip_xml_comments(text)
    entries: dict[str, list[tuple[int, str, str]]] = defaultdict(list)
    langs = set(re.findall(r'Language="([^"]+)"', active))
    for lang in sorted(langs):
        if lang != expected:
            report.error(f"{rel} uses unexpected Language={lang!r}; expected {expected}")

    for match in re.finditer(r"<(Replace|Row)\s+([^>]+?)>(.*?)</\1>", active, flags=re.S):
        kind, attrs, body = match.group(1), match.group(2), match.group(3)
        tag_m = re.search(r'Tag="([^"]*)"', attrs)
        if not tag_m:
            report.error(f"{rel}: localization entry missing Tag")
            continue
        tag = tag_m.group(1)
        line = active[: match.start()].count("\n") + 1
        if tag != tag.strip():
            report.error(f"{rel}:{line}: Tag has leading/trailing space: {tag!r}")
        text_m = re.search(r"<Text>(.*?)</Text>", body, flags=re.S)
        body_text = text_m.group(1) if text_m else ""
        if kind == "Row" and base_tags is not None and tag in base_tags:
            report.error(f"{rel}:{line}: <Row> on a base-game Tag {tag!r} -> INSERT fails with UNIQUE; use <Replace>")
        entries[tag.strip()].append((line, kind, body_text))

    resolved: dict[str, str] = {}
    for tag, rows in entries.items():
        resolved[tag] = rows[-1][2]
        if len(rows) > 1:
            texts = {t for _, _, t in rows}
            lines = ", ".join(str(l) for l, _, _ in rows)
            if len(texts) > 1:
                report.error(f"{rel}: duplicate Tag {tag} with differing text at lines {lines}")
            else:
                report.warn(f"{rel}: duplicate Tag {tag} with identical text at lines {lines}")
    return resolved


def detect_game_dir() -> str | None:
    env = os.environ.get("CIV6_GAME_DIR")
    if env and Path(env).exists():
        return env
    for cand in GAME_DIR_CANDIDATES:
        p = Path(os.path.expanduser(cand))
        if p.exists():
            return str(p)
    return None


def load_base_loc_tags(game_dir: str) -> set[str]:
    tags: set[str] = set()
    for pattern in ("Base/Assets/Text/**/*.xml", "DLC/**/Text/**/*.xml"):
        for f in glob.glob(os.path.join(game_dir, pattern), recursive=True):
            try:
                tags.update(re.findall(r'Tag="([^"]+)"', read_text(Path(f))))
            except OSError:
                pass
    return tags


def collect_referenced_loc(listed: list[str]) -> dict[str, set[str]]:
    """LOC_ keys referenced from registered SQL/Lua/XML (excluding lang/ and
    MABC text, which are definitions rather than consumers)."""
    refs: dict[str, set[str]] = defaultdict(set)
    for rel in listed:
        if not rel.endswith((".sql", ".lua", ".xml")) or rel.startswith("lang/"):
            continue
        if rel.endswith(".xml") and rel.startswith("MABC/"):
            continue
        path = ROOT / rel
        if not path.exists():
            continue
        text = read_text(path)
        if rel.endswith((".sql", ".lua")):
            text = strip_sql_comments(text)
        else:
            text = strip_xml_comments(text)
        for key in set(re.findall(r"\bLOC_[A-Za-z0-9_]+", text)):
            if key.endswith("_") or key in LOC_IGNORE_EXACT or re.fullmatch(r"LOC_CCB_[A-Za-z]{1,3}", key):
                continue
            refs[key].add(rel)
    return refs


def check_loc_keys(report: Report, refs: dict[str, set[str]], cn: dict[str, str], en: dict[str, str]) -> None:
    game_dir = detect_game_dir()
    base_tags = load_base_loc_tags(game_dir) if game_dir else None
    if base_tags is None:
        report.notice("CIV6_GAME_DIR not set and game install not found: only LOC_BBG_*/LOC_CCB_* keys are checked")
        own = {k: v for k, v in refs.items() if re.match(r"LOC_(BBG|CCB)_", k)}
    else:
        own = {k: v for k, v in refs.items() if k not in base_tags}
    for key in sorted(own):
        where = ", ".join(sorted(refs[key])[:2])
        external_only = all(r.startswith(EXTERNAL_DEPENDENT_DIRS) for r in refs[key])
        missing_cn = key not in cn
        missing_en = key not in en
        if not (missing_cn or missing_en):
            continue
        msg = f"{key} missing in " + ("chinese.xml" if missing_cn else "") + ("/" if missing_cn and missing_en else "") + ("english.xml" if missing_en else "") + f"  <- {where}"
        if external_only:
            report.notice(f"(external-mod key?) {msg}")
        else:
            report.error(msg)


def check_placeholders(report: Report, cn: dict[str, str], en: dict[str, str]) -> None:
    ph = re.compile(r"\{(\d+)_?[A-Za-z]*\}")
    for tag in sorted(set(cn) & set(en)):
        pc = sorted(set(ph.findall(cn[tag])))
        pe = sorted(set(ph.findall(en[tag])))
        if pc != pe:
            report.error(f"placeholder mismatch {tag}: en={pe} zh={pc}")


# ----------------------------------------------------------------------------
# SQL
# ----------------------------------------------------------------------------

SCHEMA_ABSENT = ("no such table", "no such column", "unknown database", "no such index")
SYNTAX = ("syntax error", "unrecognized token", "incomplete input")


def check_sql(report: Report, listed: list[str]) -> None:
    """Execute every statement individually. The schema is absent, so
    'no such table/column' is expected and ignored; anything else (syntax,
    constraint violations on mod-created tables) is reported."""
    for rel in sorted(listed):
        if not rel.endswith(".sql"):
            continue
        path = ROOT / rel
        if not path.exists():
            continue
        conn = sqlite3.connect(":memory:")
        try:
            for line, stmt in split_sql_statements(strip_sql_comments(read_text(path))):
                try:
                    conn.execute(stmt)
                except sqlite3.Error as exc:
                    msg = str(exc).lower()
                    if any(s in msg for s in SCHEMA_ABSENT):
                        continue
                    if any(s in msg for s in SYNTAX) or "has no column named" in msg:
                        report.error(f"SQL error in {rel}:{line}: {exc}")
                    else:
                        report.warn(f"SQL warning in {rel}:{line}: {exc}")
        finally:
            conn.close()


# ----------------------------------------------------------------------------
# Lua
# ----------------------------------------------------------------------------

LUA_PATTERNS = (
    (re.compile(r"(?<!s)\bPlayerConfiguration\["), "uses PlayerConfiguration[...] instead of PlayerConfigurations[...]"),
    (re.compile(r"GetLeaderName\(\)\s*~?=\s*[\"']LEADER_"), "compares GetLeaderName() (display name) with a LEADER_* type constant; use GetLeaderTypeName()"),
    (re.compile(r"GetCivilizationName\(\)\s*~?=\s*[\"']CIVILIZATION_"), "compares GetCivilizationName() with a CIVILIZATION_* type constant; use GetCivilizationTypeName()"),
)


def check_lua(report: Report, listed: list[str]) -> None:
    for rel in sorted(listed):
        if not rel.endswith(".lua"):
            continue
        path = ROOT / rel
        if not path.exists():
            continue
        text = read_text(path)
        for lineno, line in enumerate(text.splitlines(), 1):
            stripped = line.lstrip()
            if stripped.startswith("--"):
                continue
            code = re.sub(r"--.*$", "", line)
            for pat, why in LUA_PATTERNS:
                if pat.search(code):
                    report.error(f"{rel}:{lineno}: {why}: {stripped.strip()[:100]}")


# ----------------------------------------------------------------------------

def main() -> int:
    report = Report()
    root = parse_modinfo(report)
    listed, _referenced = check_modinfo(report, root)

    game_dir = detect_game_dir()
    base_tags = load_base_loc_tags(game_dir) if game_dir else None
    if game_dir:
        report.notice(f"base-game text scanned from {game_dir}: {len(base_tags)} tags")
    cn = parse_lang(ROOT / "lang" / "chinese.xml", report, base_tags)
    en = parse_lang(ROOT / "lang" / "english.xml", report, base_tags)

    refs = collect_referenced_loc(listed)
    check_loc_keys(report, refs, cn, en)
    check_placeholders(report, cn, en)

    check_sql(report, listed)
    check_lua(report, listed)

    for msg in report.notices:
        print(f"NOTE: {msg}")
    for msg in report.warnings:
        print(f"WARNING: {msg}")
    for msg in report.errors:
        print(f"ERROR: {msg}")

    if report.errors:
        print(f"FAILED: {len(report.errors)} error(s), {len(report.warnings)} warning(s), {len(report.notices)} note(s)")
        return 1
    print(f"OK: all checked invariants passed ({len(report.warnings)} warning(s), {len(report.notices)} note(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
