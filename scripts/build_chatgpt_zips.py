#!/usr/bin/env python3
"""Build the ChatGPT (Codex) submission zips, with the ChatGPT-only lines added back.

Claude's plugin directory reads plugins/<slug> straight from this repo, so lines that
must not reach Claude live in scripts/chatgpt-only-lines.json instead. This script
copies each plugin's tracked files into <slug>.zip (wrapped in a <slug>/ folder),
inserting those lines into SKILL.md. Nothing in plugins/ is changed.

  python3 scripts/build_chatgpt_zips.py                 # all plugins, to the dated folder
  python3 scripts/build_chatgpt_zips.py writer code     # only these
  python3 scripts/build_chatgpt_zips.py --out DIR       # somewhere else
  python3 scripts/build_chatgpt_zips.py --check --against 0516357
      # build to a temp folder, check every zip, and compare its SKILL.md and
      # ChatGPT manifest with a git ref (here: main before the Claude fix)

Exit code 1 if any build or check fails. Standard library only.
"""

import argparse
import datetime
import hashlib
import json
import pathlib
import subprocess
import sys
import tempfile
import zipfile

REPO = pathlib.Path(__file__).resolve().parent.parent
LINES_FILE = REPO / "scripts" / "chatgpt-only-lines.json"
DEFAULT_OUT = pathlib.Path.home() / "Documents" / "B12 Tasks" / "Codex Plugins"
FIXED_TIME = (1980, 1, 1, 0, 0, 0)  # same bytes on every build
SKIP_NAMES = {".DS_Store"}


def sha(data):
    return hashlib.sha256(data).hexdigest()[:12]


def git(*args):
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, check=True).stdout


def plugin_slugs():
    return sorted(p.parent.parent.name for p in (REPO / "plugins").glob("*/.codex-plugin/plugin.json"))


def tracked_files(slug):
    out = git("ls-files", "-z", f"plugins/{slug}").decode()
    rels = [pathlib.PurePosixPath(p).relative_to(f"plugins/{slug}").as_posix() for p in out.split("\0") if p]
    return sorted(r for r in rels if pathlib.PurePosixPath(r).name not in SKIP_NAMES)


def chatgpt_skill(slug, entry):
    """Return (skill path, SKILL.md text with the ChatGPT-only lines inserted)."""
    path = REPO / "plugins" / slug / entry["skill"]
    text = path.read_text(encoding="utf-8")
    after, insert = entry["after"], entry["insert"]
    if text.count(after) != 1:
        raise SystemExit(f"{slug}: the anchor text appears {text.count(after)} times in {entry['skill']}, expected once")
    if insert in text:
        raise SystemExit(f"{slug}: {entry['skill']} already contains the ChatGPT-only lines")
    i = text.index(after) + len(after)
    return entry["skill"], text[:i] + insert + text[i:]


def build(slug, entry, out_dir):
    files = tracked_files(slug)
    override = dict([chatgpt_skill(slug, entry)]) if entry else {}
    zpath = out_dir / f"{slug}.zip"
    with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in files:
            data = override[rel].encode("utf-8") if rel in override else (REPO / "plugins" / slug / rel).read_bytes()
            info = zipfile.ZipInfo(f"{slug}/{rel}", FIXED_TIME)
            info.external_attr = 0o644 << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, data)
    return zpath


def unquote_description(line):
    """'description: "a \\"b\\""' -> 'a "b"'; an unquoted value is returned as is."""
    value = line.split(":", 1)[1].strip()
    if value.startswith('"') and value.endswith('"'):
        value = value[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return value


def same_apart_from_quoting(a, b):
    """True if a and b differ only in whether the frontmatter description is quoted."""
    la, lb = a.splitlines(), b.splitlines()
    if len(la) != len(lb):
        return False
    diffs = [i for i, (x, y) in enumerate(zip(la, lb)) if x != y]
    return (len(diffs) == 1 and la[diffs[0]].startswith("description:") and lb[diffs[0]].startswith("description:")
            and unquote_description(la[diffs[0]]) == unquote_description(lb[diffs[0]]))


def display_name(manifest_bytes):
    m = json.loads(manifest_bytes)
    return (m.get("interface") or {}).get("displayName") or m.get("displayName") or m.get("name")


def check(slug, entry, zpath, against):
    """Return a result dict; result['ok'] is False on any failure."""
    r = {"plugin": slug, "problems": [], "notes": []}
    with zipfile.ZipFile(zpath) as z:
        names = sorted(n.split("/", 1)[1] for n in z.namelist())
        files = {n: z.read(f"{slug}/{n}") for n in names}
    expected = tracked_files(slug)
    if names != expected:
        r["problems"].append(f"zip files differ from the repo: {sorted(set(names) ^ set(expected))}")
    skill_rel = entry["skill"] if entry else None
    for rel in names:
        if rel != skill_rel and files[rel] != (REPO / "plugins" / slug / rel).read_bytes():
            r["problems"].append(f"{rel} differs from the repo")
    r["name"] = display_name(files[".codex-plugin/plugin.json"])
    if entry:
        zskill = files[skill_rel].decode("utf-8")
        repo_skill = (REPO / "plugins" / slug / skill_rel).read_text(encoding="utf-8")
        r["line_back"] = zskill.count(entry["after"] + entry["insert"]) == 1
        if not r["line_back"]:
            r["problems"].append("ChatGPT-only lines are not in place")
        if zskill.replace(entry["insert"], "", 1) != repo_skill:
            r["problems"].append("SKILL.md has changes other than the ChatGPT-only lines")
        r["skill_sha"] = sha(files[skill_rel])
    else:
        r["line_back"] = None
        r["notes"].append("no ChatGPT-only lines for this plugin")
    if against:
        ref_files = git("ls-tree", "-r", "--name-only", against, f"plugins/{slug}").decode().split()
        if skill_rel and f"plugins/{slug}/{skill_rel}" in ref_files:
            ref_skill = git("show", f"{against}:plugins/{slug}/{skill_rel}")
            r["ref_sha"] = sha(ref_skill)
            if files[skill_rel] == ref_skill:
                r["vs_ref"] = "identical"
            elif same_apart_from_quoting(files[skill_rel].decode("utf-8"), ref_skill.decode("utf-8")):
                r["vs_ref"] = "identical apart from quotes around the description"
            else:
                r["vs_ref"] = "differs"
                r["problems"].append(f"SKILL.md differs from {against}")
        ref_name = display_name(git("show", f"{against}:plugins/{slug}/.codex-plugin/plugin.json"))
        if ref_name != r["name"]:
            r["problems"].append(f"ChatGPT name changed: {ref_name!r} -> {r['name']!r}")
        changed = [p.split("/", 2)[2] for p in git("diff", "--name-only", against, "--", f"plugins/{slug}").decode().split()]
        r["other_changes"] = [c for c in changed if c != skill_rel and pathlib.PurePosixPath(c).name not in SKIP_NAMES]
    r["ok"] = not r["problems"]
    return r


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("plugins", nargs="*", help="plugin slugs (default: every plugin with a .codex-plugin manifest)")
    ap.add_argument("--out", type=pathlib.Path, help="output folder (default: ~/Documents/B12 Tasks/Codex Plugins/<today>)")
    ap.add_argument("--check", action="store_true", help="check every zip after building (builds to a temp folder unless --out is given)")
    ap.add_argument("--against", metavar="REF", help="with --check: compare SKILL.md and the ChatGPT name with this git ref")
    ap.add_argument("--json", type=pathlib.Path, help="with --check: also write the results to this JSON file")
    a = ap.parse_args()

    lines = json.loads(LINES_FILE.read_text(encoding="utf-8"))["plugins"]
    slugs = a.plugins or plugin_slugs()
    unknown = [s for s in slugs if not (REPO / "plugins" / s / ".codex-plugin" / "plugin.json").is_file()]
    if unknown:
        raise SystemExit(f"not a ChatGPT plugin: {', '.join(unknown)}")

    tmp = tempfile.TemporaryDirectory() if a.check and not a.out else None
    out = pathlib.Path(tmp.name) if tmp else (a.out or DEFAULT_OUT / datetime.date.today().isoformat())
    out.mkdir(parents=True, exist_ok=True)

    zips = {s: build(s, lines.get(s), out) for s in slugs}
    if not a.check:
        for s, z in zips.items():
            print(f"{z}  ({'with' if s in lines else 'no'} ChatGPT-only lines)")
        return 0

    results = [check(s, lines.get(s), z, a.against) for s, z in zips.items()]
    head = "Plugin | ChatGPT name | Line back | SKILL.md (zip) | " + (f"vs {a.against} | Other files changed since {a.against} | " if a.against else "") + "Result"
    print(head)
    print(" | ".join("---" for _ in head.split(" | ")))
    for r in results:
        row = [r["plugin"], r["name"], {True: "yes", False: "NO", None: "n/a"}[r["line_back"]], r.get("skill_sha", "")]
        if a.against:
            row += [r.get("vs_ref", ""), ", ".join(r.get("other_changes", [])) or "none"]
        row.append("pass" if r["ok"] else "FAIL: " + "; ".join(r["problems"]))
        print(" | ".join(row))
    failed = sum(not r["ok"] for r in results)
    print(f"\n{len(results) - failed} of {len(results)} passed")
    if a.json:
        a.json.write_text(json.dumps({"against": a.against, "head": git("rev-parse", "--short", "HEAD").decode().strip(),
                                       "results": results}, indent=2, ensure_ascii=False) + "\n")
    if tmp:
        tmp.cleanup()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
