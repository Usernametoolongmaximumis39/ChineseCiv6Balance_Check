#!/usr/bin/env python3
"""Static verification for CCB (ChineseCiv6Balance).

Checks modinfo integrity, localization conventions, and a few high-confidence
SQL/Lua invariants. Exit 0 when all required checks pass.
"""

from __future__ import annotations

import re
import sqlite3
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODINFO = ROOT / "CCB.modinfo"

# Criteria that cannot be active together. Used only to ignore LoadOrder
# collisions between mutually exclusive action blocks.
EXCLUSIVE_CRITERIA_PAIRS = {
    frozenset({"BBGExpanded_WIP", "BBGExpanded_Release"}),
}

# Truncated prefixes produced by Lua/SQL string concatenation.
LOC_PREFIX_IGNORE = {
    "LOC_CCB_C",
    "LOC_CCB_CS_",
    "LOC_CCB_H",
    "LOC_CCB_I",
    "LOC_CCB_RESEARCH_",
    "LOC_CCB_SAT_",
    "LOC_CCB_T",
}

SKIP_DISK_PREFIXES = (
    ".git/",
    "dev_script/",
    "docs/",
    "tools/",
    "art/",
    "knowledge/",
    "Platforms/",
)
SKIP_DISK_NAMES = {
    ".gitignore",
    "AGENTS.md",
    "LICENSE",
    "README.md",
    "QFENG",
    "CCB.modinfo",
}


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.warnings: list[str] = []

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def warn(self, msg: str) -> None:
        self.warnings.append(msg)


def strip_xml_comments(text: str) -> str:
    return re.sub(r"<!--.*?-->", "", text, flags=re.S)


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


def check_modinfo(report: Report, root: ET.Element) -> tuple[set[str], set[str]]:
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
        seen = set()
        for path in listed:
            if path in seen:
                report.error(f"Duplicate <Files> entry: {path}")
            seen.add(path)

    referenced: set[str] = set()
    action_ids: dict[str, list[str]] = defaultdict(list)
    load_orders: dict[tuple[str, str, str, str], list[tuple[str, tuple[str, ...]]]] = defaultdict(list)

    for section_name, action in iter_actions(root):
        aid = action.get("id")
        if aid:
            action_ids[f"{section_name}:{aid}"].append(action.tag)
        for crit_el in action.findall("Criteria"):
            cid = (crit_el.text or "").strip()
            if not cid:
                continue
            if cid not in criteria:
                report.error(
                    f"Action {aid or action.tag} references undefined Criteria {cid!r}"
                )
            elif cid != cid.strip() or cid.lower() != cid and cid.lower() in {c.lower() for c in criteria} and cid not in criteria:
                report.error(f"Criteria {cid!r} does not match a defined id exactly")
        for path in action_files(action):
            referenced.add(path)
            if path not in listed_set:
                report.error(f"Action file {path} is not listed in <Files>")
            if not (ROOT / path).exists():
                report.error(f"Action file missing on disk: {path}")

        props = action.find("Properties")
        load_order = None
        lua_context = ""
        if props is not None:
            lo = props.find("LoadOrder")
            if lo is not None and lo.text and lo.text.strip():
                load_order = lo.text.strip()
            ctx = props.find("LuaContext")
            if ctx is not None and ctx.text and ctx.text.strip():
                lua_context = ctx.text.strip()
        crits = tuple(
            (c.text or "").strip() for c in action.findall("Criteria") if (c.text or "").strip()
        )
        if load_order is not None:
            # ReplaceUIScript LoadOrder only matters within the same LuaContext.
            scope = lua_context if action.tag == "ReplaceUIScript" else ""
            load_orders[(section_name, action.tag, load_order, scope)].append(
                (aid or "(no-id)", crits)
            )

    for key, tags in action_ids.items():
        if len(tags) > 1:
            report.error(f"Duplicate action id {key} ({', '.join(tags)})")

    for (section_name, tag, load_order, scope), blocks in load_orders.items():
        if len(blocks) < 2:
            continue
        # Ignore collisions whose criteria sets are pairwise exclusive.
        exclusive = True
        for i, (_, crits_a) in enumerate(blocks):
            for _, crits_b in blocks[i + 1 :]:
                pair_exclusive = False
                for a in crits_a:
                    for b in crits_b:
                        if frozenset({a, b}) in EXCLUSIVE_CRITERIA_PAIRS:
                            pair_exclusive = True
                if not pair_exclusive:
                    exclusive = False
        scope_note = f" context={scope}" if scope else ""
        label = (
            f"{section_name}/{tag} LoadOrder {load_order}{scope_note}: "
            + ", ".join(name for name, _ in blocks)
        )
        if exclusive:
            report.warn(f"Mutually exclusive {label}")
        elif tag == "ImportFiles":
            # ImportFiles only registers VFS paths; shared LoadOrder is not a data race.
            report.warn(f"Shared ImportFiles {label}")
        else:
            report.error(
                f"LoadOrder collision {section_name}/{tag} LoadOrder {load_order}{scope_note}: "
                + ", ".join(f"{name}{list(crits)}" for name, crits in blocks)
            )

    for path in listed:
        if not (ROOT / path).exists():
            report.error(f"<Files> entry missing on disk: {path}")
        if path not in referenced:
            report.warn(f"<Files> entry is not referenced by any action: {path}")

    # Disk leftovers: warn only. Unloaded legacy files are documented, not fatal.
    for dirpath in ROOT.rglob("*"):
        if not dirpath.is_file():
            continue
        rel = dirpath.relative_to(ROOT).as_posix()
        if rel in SKIP_DISK_NAMES or rel.startswith(SKIP_DISK_PREFIXES):
            continue
        if rel not in listed_set:
            report.warn(f"Disk file is not registered in CCB.modinfo: {rel}")

    return listed_set, referenced


def parse_lang(path: Path, report: Report) -> dict[str, str]:
    try:
        ET.parse(path)
    except ET.ParseError as exc:
        report.error(f"{path.relative_to(ROOT)} is not well-formed XML: {exc}")
        return {}

    text = path.read_text(encoding="utf-8")
    active = strip_xml_comments(text)
    entries: dict[str, list[tuple[int, str]]] = defaultdict(list)
    langs = set(re.findall(r'Language="([^"]+)"', active))
    expected = "zh_Hans_CN" if path.name == "chinese.xml" else "en_US"
    for lang in sorted(langs):
        if lang != expected:
            report.error(f"{path.name} uses unexpected Language={lang!r}; expected {expected}")

    for match in re.finditer(
        r'<(Replace|Row)\s+([^>]+)>(.*?)</\1>', active, flags=re.S
    ):
        attrs = match.group(2)
        tag_m = re.search(r'Tag="([^"]*)"', attrs)
        if not tag_m:
            report.error(f"{path.name}: localization entry missing Tag")
            continue
        tag = tag_m.group(1)
        if tag != tag.strip():
            report.error(f"{path.name}: Tag has leading/trailing space: {tag!r}")
        text_m = re.search(r"<Text>(.*?)</Text>", match.group(3), flags=re.S)
        body = text_m.group(1) if text_m else ""
        line = active[: match.start()].count("\n") + 1
        entries[tag.strip()].append((line, body))

    resolved: dict[str, str] = {}
    for tag, rows in entries.items():
        resolved[tag] = rows[-1][1]
        if len(rows) > 1:
            texts = {body for _, body in rows}
            lines = [str(line) for line, _ in rows]
            if len(texts) > 1:
                report.error(
                    f"{path.name}: duplicate Tag {tag} with differing text at lines {', '.join(lines)}"
                )
            else:
                report.warn(
                    f"{path.name}: duplicate Tag {tag} with identical text at lines {', '.join(lines)}"
                )
    return resolved


def collect_referenced_loc(listed: set[str]) -> set[str]:
    keys: set[str] = set()
    for rel in listed:
        path = ROOT / rel
        if path.suffix.lower() not in {".sql", ".lua", ".xml"}:
            continue
        if rel.startswith("lang/"):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        if path.suffix.lower() == ".sql":
            text = re.sub(r"--.*?$", "", text, flags=re.M)
        elif path.suffix.lower() == ".lua":
            text = re.sub(r"--.*?$", "", text, flags=re.M)
        else:
            text = strip_xml_comments(text)
        keys.update(re.findall(r"LOC_(?:BBG|CCB)_[A-Z0-9_]+", text))
    return {k for k in keys if k not in LOC_PREFIX_IGNORE and not k.endswith("_")}


def check_sql(report: Report, listed: set[str]) -> None:
    for rel in sorted(listed):
        if not rel.endswith(".sql"):
            continue
        path = ROOT / rel
        sql = path.read_text(encoding="utf-8", errors="replace")
        # Civ 6 SQL is SQLite-like. Strip comments and try to execute; ignore
        # missing base-game tables, but fail on real syntax errors.
        try:
            conn = sqlite3.connect(":memory:")
            conn.executescript(sql)
        except sqlite3.Error as exc:
            msg = str(exc).lower()
            if "syntax error" in msg or "unrecognized token" in msg:
                report.error(f"SQL syntax error in {rel}: {exc}")
        finally:
            try:
                conn.close()
            except Exception:
                pass


def check_lua(report: Report, listed: set[str]) -> None:
    for rel in sorted(listed):
        if not rel.endswith(".lua"):
            continue
        text = (ROOT / rel).read_text(encoding="utf-8", errors="replace")
        if re.search(r"\bPlayerConfiguration\b", text) and "PlayerConfigurations" not in text.replace(
            "PlayerConfiguration", ""
        ):
            # Flag singular API even if the plural also appears in the file.
            pass
        if re.search(r"(?<!s)\bPlayerConfiguration\[", text):
            report.error(f"{rel}: uses PlayerConfiguration[...] instead of PlayerConfigurations[...]")
        if "CleanSwedenUiInCityState" in text and "IsHuman() == false" in text:
            report.error(
                f"{rel}: CleanSwedenUiInCityState still treats non-humans as city-states"
            )


def check_known_text(report: Report, cn: dict[str, str], en: dict[str, str]) -> None:
    checks = [
        ("zh", cn, "LOC_BELIEF_DANCE_OF_THE_AURORA_DESCRIPTION", "住房"),
        ("en", en, "LOC_BELIEF_DANCE_OF_THE_AURORA_NAME", "Rain God"),
        ("en", en, "LOC_BELIEF_DANCE_OF_THE_AURORA_DESCRIPTION", "Housing"),
        ("zh", cn, "LOC_PROMOTION_GARRISON_DESCRIPTION", "+7"),
        ("en", en, "LOC_PROMOTION_GARRISON_DESCRIPTION", "+7"),
        ("zh", cn, "LOC_BUILDING_HANGAR_DESCRIPTION", "+1"),
        ("en", en, "LOC_GOVERNOR_PROMOTION_PARKS_RECREATION_DESCRIPTION", "+3 [ICON_CULTURE]"),
        ("en", en, "LOC_TRAIT_LEADER_AMBIORIX_DESCRIPTION", "25%"),
        ("en", en, "LOC_GOVERNOR_PROMOTION_RESOURCE_MANAGER_EXPEDITION_DESCRIPTION", "+2"),
    ]
    for lang, table, tag, needle in checks:
        text = table.get(tag, "")
        if needle not in text:
            report.error(f"{lang} {tag} is missing expected text {needle!r}")
        if tag == "LOC_PROMOTION_GARRISON_DESCRIPTION" and "+10" in text:
            report.error(f"{lang} {tag} still says +10")
        if tag == "LOC_BELIEF_DANCE_OF_THE_AURORA_DESCRIPTION" and lang == "en" and "Tundra" in text:
            report.error("English Dance of the Aurora text was not updated to Rain God")


def main() -> int:
    report = Report()
    root = parse_modinfo(report)
    listed, _referenced = check_modinfo(report, root)

    cn = parse_lang(ROOT / "lang" / "chinese.xml", report)
    en = parse_lang(ROOT / "lang" / "english.xml", report)
    referenced = collect_referenced_loc(listed)
    for key in sorted(referenced):
        if key not in cn:
            report.error(f"chinese.xml missing referenced key {key}")
        if key not in en:
            report.error(f"english.xml missing referenced key {key}")

    check_sql(report, listed)
    check_lua(report, listed)
    check_known_text(report, cn, en)

    for msg in report.warnings:
        print(f"WARNING: {msg}")
    for msg in report.errors:
        print(f"ERROR: {msg}")

    if report.errors:
        print(f"FAILED: {len(report.errors)} error(s), {len(report.warnings)} warning(s)")
        return 1
    print(f"OK: all checked invariants passed ({len(report.warnings)} warning(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
