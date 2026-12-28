#!/usr/bin/env python3
"""Read-only static checks for ChineseCiv6Balance (CCB).

Usage:
    python3 dev_script/verify_ccb.py

Exit code 0 means every checked invariant passed. Warnings are printed but do
not fail the run. This script never writes project files.
"""
from __future__ import annotations

import os
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MODINFO = ROOT / "CCB.modinfo"

ERRORS: list[str] = []
WARNINGS: list[str] = []


def error(msg: str) -> None:
    ERRORS.append(msg)


def warn(msg: str) -> None:
    WARNINGS.append(msg)


def strip_xml_comments(text: str) -> str:
    return re.sub(r"<!--.*?-->", "", text, flags=re.S)


def parse_xml(path: Path) -> ET.Element:
    raw = path.read_text(encoding="utf-8")
    try:
        return ET.fromstring(strip_xml_comments(raw))
    except ET.ParseError as exc:
        error(f"{path.relative_to(ROOT)}: XML parse error: {exc}")
        raise


def check_modinfo() -> dict:
    raw = MODINFO.read_text(encoding="utf-8")
    try:
        root = ET.fromstring(strip_xml_comments(raw))
    except ET.ParseError as exc:
        error(f"CCB.modinfo: XML parse error: {exc}")
        return {}

    defined = {c.get("id") for c in root.findall("./ActionCriteria/Criteria") if c.get("id")}
    if not defined:
        error("CCB.modinfo: no ActionCriteria defined")

    for el in root.iter("Criteria"):
        if el.get("id"):
            continue
        name = (el.text or "").strip()
        if not name:
            continue
        if name not in defined:
            error(f"CCB.modinfo: Criteria '{name}' is undefined or case-mismatched")

    action_ids: dict[tuple[str, str, str], int] = Counter()
    files_in_actions: list[str] = []
    load_orders: dict[tuple[str, str, str], list[str]] = defaultdict(list)

    for parent_name in ("FrontEndActions", "InGameActions"):
        parent = root.find(parent_name)
        if parent is None:
            continue
        for action in list(parent):
            aid = action.get("id")
            if not aid:
                error(f"CCB.modinfo: {parent_name}/{action.tag} is missing an id")
            else:
                action_ids[(parent_name, action.tag, aid)] += 1
            props = action.find("Properties")
            if props is not None:
                lo = props.find("LoadOrder")
                if lo is not None and (lo.text or "").strip():
                    load_orders[(parent_name, action.tag, lo.text.strip())].append(aid or action.tag)
            for f in action.findall("File"):
                if f.text and f.text.strip():
                    files_in_actions.append(f.text.strip())
            if props is not None:
                lua_replace = props.find("LuaReplace")
                if lua_replace is not None and lua_replace.text:
                    files_in_actions.append(lua_replace.text.strip())

    for (parent_name, tag, aid), count in action_ids.items():
        if count > 1:
            error(f"CCB.modinfo: duplicate action id '{aid}' in {parent_name}/{tag}")

    files_section: list[str] = []
    files_el = root.find("Files")
    if files_el is None:
        error("CCB.modinfo: missing <Files> section")
    else:
        for f in files_el.findall("File"):
            if f.text and f.text.strip():
                files_section.append(f.text.strip())

    referenced = set(files_in_actions) | set(files_section)
    for ref in sorted(referenced):
        if not (ROOT / ref).exists():
            error(f"CCB.modinfo: referenced file missing on disk: {ref}")

    for ref in sorted(set(files_in_actions) - set(files_section)):
        error(f"CCB.modinfo: action file not listed in <Files>: {ref}")

    for ref in sorted(set(files_section) - set(files_in_actions)):
        warn(f"CCB.modinfo: <Files> entry not used by any action: {ref}")

    disk = set()
    for dp, dns, fns in os.walk(ROOT):
        dns[:] = [d for d in dns if d != ".git"]
        for fn in fns:
            disk.add(os.path.relpath(os.path.join(dp, fn), ROOT).replace("\\", "/"))

    ignore_unloaded = {
        "CCB.modinfo",
        "README.md",
        "LICENSE",
        "QFENG",
        ".gitignore",
        "icons/CCB.jpg",
        "dev_script/lang_update.py",
        "dev_script/verify_ccb.py",
        "MABC/标准写法.sql",
        "MABC/NEW_ADJACENCY_BONUS_BY_RUIVO.files",
    }
    for path in sorted(disk):
        if path in ignore_unloaded or path.startswith(("lang/", "dev_script/")):
            continue
        if Path(path).suffix.lower() in {".sql", ".lua", ".xml"} and path not in referenced:
            warn(f"on disk but not loaded by CCB.modinfo: {path}")

    # Shared LoadOrder is only an error when two UpdateDatabase blocks can load together
    # and are not mutually exclusive victory/settings variants.
    exclusive_prefixes = (
        "Victory",
        "GlobalVictory",
        "BBG_Expanded_",
    )
    for (parent_name, tag, lo), ids in load_orders.items():
        if tag != "UpdateDatabase" or len(ids) < 2:
            continue
        if all(any(i.startswith(p) for p in exclusive_prefixes) or i == "Settlers" for i in ids):
            continue
        # Remaining collisions that can be active together are errors.
        error(f"CCB.modinfo: UpdateDatabase LoadOrder {lo} shared by {ids}")

    return {"referenced": referenced}


def iter_sql_files():
    for path in sorted(ROOT.rglob("*.sql")):
        if ".git" in path.parts:
            continue
        yield path


def uncommented_sql(text: str) -> str:
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    lines = []
    for line in text.splitlines():
        if line.lstrip().startswith("--"):
            continue
        in_str = False
        out = []
        i = 0
        while i < len(line):
            ch = line[i]
            if ch == "'":
                in_str = not in_str
                out.append(ch)
            elif not in_str and ch == "-" and i + 1 < len(line) and line[i + 1] == "-":
                break
            else:
                out.append(ch)
            i += 1
        lines.append("".join(out))
    return "\n".join(lines)


LOC_RE = re.compile(r"\b((?:LOC_|BBG_LOC_|CCB_LOC_)[A-Z0-9_]+)\b")


def parse_lang(path: Path) -> tuple[list[dict], list[str]]:
    raw = path.read_text(encoding="utf-8")
    text = strip_xml_comments(raw)
    try:
        ET.fromstring(text)
    except ET.ParseError as exc:
        error(f"{path.relative_to(ROOT)}: XML parse error: {exc}")
    entries = []
    for m in re.finditer(
        r'<(Replace|Row)\s+Tag="([^"]+)"\s+Language="([^"]+)"\s*>\s*<Text>(.*?)</Text>\s*</\1>',
        text,
        flags=re.S,
    ):
        entries.append({"kind": m.group(1), "tag": m.group(2), "lang": m.group(3), "text": m.group(4)})
    langs = re.findall(r'Language="([^"]+)"', text)
    return entries, langs


def check_sql_and_loc() -> None:
    loc_refs: dict[str, str] = {}
    defined_req = set()
    belief_refs_city_center = False

    for path in iter_sql_files():
        rel = str(path.relative_to(ROOT))
        body = uncommented_sql(path.read_text(encoding="utf-8"))
        if body.count("'") % 2 != 0:
            error(f"{rel}: odd number of single quotes after comment strip")
        for loc in LOC_RE.findall(body):
            loc_refs.setdefault(loc, rel)
        if "BBG_REQUIRES_PLOT_IS_CITY_CENTER" in body and "INSERT" in body and "Requirements" in body:
            if "BBG_REQUIRES_PLOT_IS_CITY_CENTER" in body:
                defined_req.add(rel)
        if rel == "sql/Base/Beliefs.sql" and "BBG_REQUIRES_PLOT_IS_CITY_CENTER" in body:
            belief_refs_city_center = True

    if belief_refs_city_center and "sql/Base/_base_utils.sql" not in defined_req and "sql/_utils.sql" not in defined_req:
        error("BBG_REQUIRES_PLOT_IS_CITY_CENTER is used by Beliefs.sql but not defined in a preload utils file")

    zh_entries, zh_langs = parse_lang(ROOT / "lang/chinese.xml")
    en_entries, en_langs = parse_lang(ROOT / "lang/english.xml")

    if any(lang == "zh_CN" for lang in zh_langs):
        error('lang/chinese.xml contains Language="zh_CN"; expected zh_Hans_CN')
    unexpected_zh = sorted({lang for lang in zh_langs if lang != "zh_Hans_CN"})
    if unexpected_zh:
        error(f"lang/chinese.xml unexpected Language tags: {unexpected_zh}")
    unexpected_en = sorted({lang for lang in en_langs if lang != "en_US"})
    if unexpected_en:
        error(f"lang/english.xml unexpected Language tags: {unexpected_en}")

    def check_dups(entries: list[dict], label: str) -> None:
        counts = Counter((e["tag"], e["lang"]) for e in entries if e["kind"] == "Replace")
        for (tag, lang), n in sorted(counts.items()):
            if n > 1:
                error(f"{label}: duplicate active Replace Tag={tag} Language={lang} x{n}")

    check_dups(zh_entries, "lang/chinese.xml")
    check_dups(en_entries, "lang/english.xml")

    zh_tags = {e["tag"] for e in zh_entries}
    en_tags = {e["tag"] for e in en_entries}
    for loc, rel in sorted(loc_refs.items()):
        if not loc.startswith(("LOC_BBG_", "LOC_CCB_", "BBG_LOC_", "CCB_LOC_")):
            continue
        if loc not in zh_tags:
            error(f"SQL-referenced {loc} missing in lang/chinese.xml (e.g. {rel})")
        if loc not in en_tags:
            error(f"SQL-referenced {loc} missing in lang/english.xml (e.g. {rel})")


def check_lua() -> None:
    for path in sorted(ROOT.rglob("*.lua")):
        if ".git" in path.parts:
            continue
        rel = str(path.relative_to(ROOT))
        raw = path.read_text(encoding="utf-8")
        body = re.sub(r"--\[\[.*?\]\]", "", raw, flags=re.S)
        for i, line in enumerate(body.splitlines(), 1):
            stripped = line.lstrip()
            if stripped.startswith("--"):
                continue
            code = line.split("--", 1)[0]
            if re.search(r"PlayerConfiguration\[", code):
                error(f"{rel}:{i}: PlayerConfiguration should be PlayerConfigurations")
            if "!=" in code:
                error(f"{rel}:{i}: Lua does not support '!='")
            if "math.random" in code:
                error(f"{rel}:{i}: math.random in a gameplay/UI script is a multiplayer desync hazard")
        if rel == "lua/BBG_Expanded/Thule.lua":
            if "Map.GetCityPlot.GetWorkingCity" in raw:
                error(f"{rel}: invalid Map.GetCityPlot.GetWorkingCity call")
            if "GetPlotPurchaseCity" in raw and "pCity ~= nil" not in raw and "if pCity" not in raw:
                error(f"{rel}: GetPlotPurchaseCity result is not nil-checked")
        if rel == "scripts/bbg_script.lua" and "CleanSwedenUiInCityState" in raw:
            if "IsHuman() == false" in raw and "IsMinor()" not in raw:
                error(f"{rel}: CleanSwedenUiInCityState still uses IsHuman() instead of IsMinor()")


def main() -> int:
    check_modinfo()
    check_sql_and_loc()
    check_lua()

    if WARNINGS:
        print("WARNINGS:")
        for msg in WARNINGS:
            print(f"  - {msg}")
        print()
    if ERRORS:
        print("ERRORS:")
        for msg in ERRORS:
            print(f"  - {msg}")
        print(f"\n{len(ERRORS)} error(s), {len(WARNINGS)} warning(s)")
        return 1
    print(f"OK: all checked invariants passed ({len(WARNINGS)} warning(s))")
    return 0


if __name__ == "__main__":
    sys.exit(main())
