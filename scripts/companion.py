#!/usr/bin/env python3
"""code-companion CLI: extract -> assemble -> verify -> render.

Semi-automated companion-file generator for fast, structure-preserving code review.
Given a GitHub PR, git commit, commit range, or local working-tree diff, produces:
  - A/<path>: original file before change
  - B/<path>: modified file after change
  - C/<path>: line-aligned Chinese companion file (same code extension as B)
  - viewer.html: interactive Before | After | Companion aligned diff viewer
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import json
import os
import re
import subprocess
import sys
import urllib.parse
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from parser_ast import build_file_slots, split_lines_keep_none  # noqa: E402


def slugify_path(relpath: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "__", relpath.replace("\\", "/"))


def run_cmd(cmd: list[str], cwd: str | None = None) -> str:
    proc = subprocess.run(
        cmd,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"Command failed ({proc.returncode}): {' '.join(cmd)}\n"
            f"STDERR: {proc.stderr.strip()}"
        )
    return proc.stdout


def _gh_fetch_file(repo: str, path: str, ref: str) -> str:
    encoded = urllib.parse.quote(path, safe="/")
    endpoint = f"repos/{repo}/contents/{encoded}?ref={ref}"
    raw = run_cmd(["gh", "api", endpoint])
    data = json.loads(raw)
    if isinstance(data, dict) and data.get("encoding") == "base64" and "content" in data:
        return base64.b64decode(data["content"]).decode("utf-8", errors="replace")
    if isinstance(data, dict) and data.get("sha"):
        blob_raw = run_cmd(["gh", "api", f"repos/{repo}/git/blobs/{data['sha']}"])
        blob = json.loads(blob_raw)
        if blob.get("encoding") == "base64" and "content" in blob:
            return base64.b64decode(blob["content"]).decode("utf-8", errors="replace")
    raise RuntimeError(f"Unsupported GitHub content response for {repo}:{path}@{ref}")


def _matches_filters(relpath: str, filters: list[str] | None) -> bool:
    if not filters:
        return True
    norm = relpath.replace("\\", "/")
    for pat in filters:
        pat_norm = pat.replace("\\", "/")
        if norm == pat_norm or fnmatch.fnmatch(norm, pat_norm):
            return True
    return False


def _git_show_optional(cwd: str, spec: str) -> str:
    proc = subprocess.run(
        ["git", "show", spec],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if proc.returncode != 0:
        return ""
    return proc.stdout


def cmd_extract(args: argparse.Namespace) -> int:
    out_dir = Path(args.out).resolve()
    for sub in ("A", "B", "C", "tasks", "explanations"):
        (out_dir / sub).mkdir(parents=True, exist_ok=True)

    meta: dict[str, Any] = {}
    file_entries: list[dict[str, Any]] = []

    if args.pr is not None:
        if not args.repo:
            raise ValueError("--repo <owner/repo> is required with --pr")
        pr_json = json.loads(
            run_cmd(
                [
                    "gh",
                    "pr",
                    "view",
                    str(args.pr),
                    "-R",
                    args.repo,
                    "--json",
                    "number,title,url,state,baseRefName,headRefName,baseRefOid,headRefOid,additions,deletions,changedFiles",
                ]
            )
        )
        # Fetch full file list with pagination via REST API so previous_filename is included
        rest_files = json.loads(
            run_cmd(
                [
                    "gh",
                    "api",
                    "--paginate",
                    f"repos/{args.repo}/pulls/{args.pr}/files?per_page=100",
                ]
            )
        )
        meta = {
            "source_type": "github_pr",
            "repo": args.repo,
            "pr_number": pr_json["number"],
            "title": pr_json["title"],
            "url": pr_json["url"],
            "state": pr_json["state"],
            "base_ref": pr_json["baseRefName"],
            "head_ref": pr_json["headRefName"],
            "base_oid": pr_json["baseRefOid"],
            "head_oid": pr_json["headRefOid"],
            "total_changed_files": pr_json["changedFiles"],
            "total_additions": pr_json["additions"],
            "total_deletions": pr_json["deletions"],
        }
        base_oid = pr_json["baseRefOid"]
        head_oid = pr_json["headRefOid"]

        for f in rest_files:
            relpath = f["filename"]
            status = f["status"].lower()  # added, modified, removed, renamed
            if not _matches_filters(relpath, args.files):
                continue
            if status == "removed":
                # B does not exist for deleted files; keep record only if explicitly requested
                continue
            prev_path = f.get("previous_filename") or relpath
            print(f"[extract] {status:8s} {relpath} (+{f.get('additions', 0)}/-{f.get('deletions', 0)})")
            a_text = "" if status == "added" else _gh_fetch_file(args.repo, prev_path, base_oid)
            b_text = _gh_fetch_file(args.repo, relpath, head_oid)
            file_entries.append(
                {
                    "path": relpath,
                    "previous_path": prev_path,
                    "status": status,
                    "additions": f.get("additions", 0),
                    "deletions": f.get("deletions", 0),
                    "a_text": a_text,
                    "b_text": b_text,
                }
            )
    elif args.commit and args.repo:
        commit_json = json.loads(
            run_cmd(["gh", "api", f"repos/{args.repo}/commits/{args.commit}"])
        )
        head_oid = commit_json["sha"]
        parents = commit_json.get("parents") or []
        base_oid = parents[0]["sha"] if parents else None
        first_line = (commit_json.get("commit", {}).get("message") or "").splitlines()[0]
        meta = {
            "source_type": "github_commit",
            "repo": args.repo,
            "title": f"{head_oid[:8]}: {first_line}",
            "url": commit_json.get("html_url"),
            "base_oid": base_oid,
            "head_oid": head_oid,
            "total_changed_files": len(commit_json.get("files") or []),
            "total_additions": commit_json.get("stats", {}).get("additions", 0),
            "total_deletions": commit_json.get("stats", {}).get("deletions", 0),
        }
        for f in commit_json.get("files") or []:
            relpath = f["filename"]
            status = f["status"].lower()
            if not _matches_filters(relpath, args.files):
                continue
            if status == "removed":
                continue
            prev_path = f.get("previous_filename") or relpath
            print(f"[extract] {status:8s} {relpath} (+{f.get('additions', 0)}/-{f.get('deletions', 0)})")
            a_text = "" if (status == "added" or not base_oid) else _gh_fetch_file(args.repo, prev_path, base_oid)
            b_text = _gh_fetch_file(args.repo, relpath, head_oid)
            file_entries.append(
                {
                    "path": relpath,
                    "previous_path": prev_path,
                    "status": status,
                    "additions": f.get("additions", 0),
                    "deletions": f.get("deletions", 0),
                    "a_text": a_text,
                    "b_text": b_text,
                }
            )
    else:
        cwd = os.path.abspath(args.cwd or ".")
        if args.commit:
            rev = args.commit
            base_rev = f"{rev}^"
            head_rev = rev
            title = run_cmd(["git", "log", "-1", "--pretty=%s", rev], cwd=cwd).strip()
            diff_raw = run_cmd(["git", "diff", "--name-status", base_rev, head_rev], cwd=cwd)
            meta = {
                "source_type": "git_commit",
                "cwd": cwd,
                "title": f"{rev[:8]}: {title}",
                "base_oid": base_rev,
                "head_oid": head_rev,
            }
        elif args.range:
            parts = args.range.split("...") if "..." in args.range else args.range.split("..")
            if len(parts) != 2:
                raise ValueError("--range must look like base..head or base...head")
            base_rev, head_rev = parts[0], parts[1]
            diff_raw = run_cmd(["git", "diff", "--name-status", args.range], cwd=cwd)
            meta = {
                "source_type": "git_range",
                "cwd": cwd,
                "title": f"Diff {args.range}",
                "base_oid": base_rev,
                "head_oid": head_rev,
            }
        else:
            # Working tree (staged or unstaged)
            base_rev = "HEAD"
            head_rev = None
            diff_cmd = ["git", "diff", "--name-status"]
            if args.staged:
                diff_cmd.append("--cached")
            diff_raw = run_cmd(diff_cmd, cwd=cwd)
            meta = {
                "source_type": "git_working_tree",
                "cwd": cwd,
                "title": "Staged diff" if args.staged else "Working-tree diff",
                "staged": bool(args.staged),
            }

        for line in diff_raw.splitlines():
            if not line.strip():
                continue
            cols = line.split("\t")
            code = cols[0]
            if code.startswith("R") and len(cols) >= 3:
                status, prev_path, relpath = "renamed", cols[1], cols[2]
            elif code == "A":
                status, prev_path, relpath = "added", cols[1], cols[1]
            elif code == "D":
                continue
            else:
                status, prev_path, relpath = "modified", cols[1], cols[1]
            if not _matches_filters(relpath, args.files):
                continue
            if head_rev is None:
                a_text = "" if status == "added" else _git_show_optional(cwd, f"HEAD:{prev_path}")
                if args.staged:
                    b_text = _git_show_optional(cwd, f":{relpath}")
                else:
                    b_text = Path(cwd, relpath).read_text(encoding="utf-8", errors="replace")
            else:
                a_text = "" if status == "added" else _git_show_optional(cwd, f"{base_rev}:{prev_path}")
                b_text = _git_show_optional(cwd, f"{head_rev}:{relpath}")
            a_cnt = len(split_lines_keep_none(a_text))
            b_cnt = len(split_lines_keep_none(b_text))
            file_entries.append(
                {
                    "path": relpath,
                    "previous_path": prev_path,
                    "status": status,
                    "additions": max(0, b_cnt - a_cnt),
                    "deletions": max(0, a_cnt - b_cnt),
                    "a_text": a_text,
                    "b_text": b_text,
                }
            )

    manifest_files: list[dict[str, Any]] = []
    for entry in file_entries:
        relpath = entry["path"]
        slug = slugify_path(relpath)
        a_path = out_dir / "A" / relpath
        b_path = out_dir / "B" / relpath
        a_path.parent.mkdir(parents=True, exist_ok=True)
        b_path.parent.mkdir(parents=True, exist_ok=True)
        a_path.write_text(entry["a_text"], encoding="utf-8", newline="\n")
        b_path.write_text(entry["b_text"], encoding="utf-8", newline="\n")

        slot_doc = build_file_slots(relpath, entry["a_text"], entry["b_text"], entry["status"])
        slot_file = out_dir / "tasks" / f"{slug}.slots.json"
        slot_file.write_text(json.dumps(slot_doc, ensure_ascii=False, indent=2), encoding="utf-8")

        manifest_files.append(
            {
                "path": relpath,
                "previous_path": entry["previous_path"],
                "slug": slug,
                "status": entry["status"],
                "language": slot_doc["language"],
                "comment_prefix": slot_doc["comment_prefix"],
                "parser_backend": slot_doc["parser_backend"],
                "additions": entry["additions"],
                "deletions": entry["deletions"],
                "a_line_count": slot_doc["a_line_count"],
                "b_line_count": slot_doc["b_line_count"],
                "slot_count": slot_doc["slot_count"],
                "replaceable_line_count": slot_doc["replaceable_line_count"],
                "slots_file": f"tasks/{slug}.slots.json",
                "explanation_file": f"explanations/{slug}.json",
                "companion_file": f"C/{relpath}",
            }
        )

    manifest = {
        "meta": meta,
        "files": manifest_files,
    }
    (out_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n[extract] Done: {len(manifest_files)} files written to {out_dir}")
    for mf in manifest_files:
        print(
            f"  - {mf['path']} ({mf['status']}, {mf['b_line_count']} lines, "
            f"{mf['slot_count']} slots, {mf['replaceable_line_count']} replaceable lines)"
        )
    return 0


def _format_comment_line(raw_entry: Any, default_indent: str, comment_prefix: str) -> str:
    if raw_entry is None:
        return ""
    if isinstance(raw_entry, dict):
        text = str(raw_entry.get("text", ""))
        indent_val = raw_entry.get("indent", default_indent)
        indent = " " * indent_val if isinstance(indent_val, int) else str(indent_val)
    else:
        text = str(raw_entry)
        indent = default_indent

    # Enforce single logical line (no embedded newlines) to guarantee line alignment
    text = text.replace("\r\n", " ").replace("\n", "；").strip()
    if not text:
        return ""
    if text.startswith(comment_prefix):
        return f"{indent}{text}"
    return f"{indent}{comment_prefix} {text}"


def cmd_assemble(args: argparse.Namespace) -> int:
    work_dir = Path(args.dir).resolve()
    manifest = json.loads((work_dir / "manifest.json").read_text(encoding="utf-8"))

    assembled_count = 0
    for mf in manifest["files"]:
        if args.file and mf["path"] != args.file:
            continue
        exp_path = work_dir / mf["explanation_file"]
        if not exp_path.exists():
            print(f"[assemble] SKIP (missing explanation): {mf['path']}")
            continue

        slot_doc = json.loads((work_dir / mf["slots_file"]).read_text(encoding="utf-8"))
        exp_doc = json.loads(exp_path.read_text(encoding="utf-8"))
        b_lines = split_lines_keep_none((work_dir / "B" / mf["path"]).read_text(encoding="utf-8"))
        c_lines = list(b_lines)  # Start from exact copy of B so locked lines are untouched
        comment_prefix = slot_doc["comment_prefix"]
        exp_slots = exp_doc.get("slots", {})

        for slot in slot_doc["slots"]:
            sid = slot["slot_id"]
            start = slot["start_line"]
            end = slot["end_line"]
            budget = slot["line_budget"]
            raw_slot = exp_slots.get(sid)
            if raw_slot is None:
                raise RuntimeError(f"{mf['path']}: missing explanation for slot {sid} (L{start}-L{end})")

            if isinstance(raw_slot, dict) and "lines" in raw_slot:
                raw_lines = raw_slot["lines"]
            else:
                raw_lines = raw_slot

            # Build line-number -> entry map
            line_map: dict[int, Any] = {}
            if isinstance(raw_lines, dict):
                for k, v in raw_lines.items():
                    ln = int(k)
                    if ln < start or ln > end:
                        raise RuntimeError(
                            f"{mf['path']} {sid}: line {ln} out of slot range [{start}, {end}]"
                        )
                    line_map[ln] = v
            elif isinstance(raw_lines, list):
                if len(raw_lines) > budget:
                    raise RuntimeError(
                        f"{mf['path']} {sid}: {len(raw_lines)} lines exceeds budget {budget} (L{start}-L{end})"
                    )
                for offset, val in enumerate(raw_lines):
                    line_map[start + offset] = val
            else:
                raise RuntimeError(f"{mf['path']} {sid}: unsupported lines format {type(raw_lines)}")

            for slot_line in slot["lines"]:
                ln = slot_line["line"]
                default_indent = slot_line["indent"]
                entry = line_map.get(ln, "")
                c_lines[ln - 1] = _format_comment_line(entry, default_indent, comment_prefix)

        out_path = work_dir / "C" / mf["path"]
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text("\n".join(c_lines) + ("\n" if c_lines else ""), encoding="utf-8", newline="\n")
        assembled_count += 1
        print(f"[assemble] OK {mf['path']} -> {out_path}")

    print(f"\n[assemble] Assembled {assembled_count} companion file(s).")
    return 0


def verify_one_file(work_dir: Path, mf: dict[str, Any]) -> dict[str, Any]:
    relpath = mf["path"]
    b_path = work_dir / "B" / relpath
    c_path = work_dir / "C" / relpath
    if not c_path.exists():
        return {"path": relpath, "ok": False, "errors": ["Companion file C does not exist"]}

    slot_doc = json.loads((work_dir / mf["slots_file"]).read_text(encoding="utf-8"))
    b_lines = split_lines_keep_none(b_path.read_text(encoding="utf-8"))
    c_lines = split_lines_keep_none(c_path.read_text(encoding="utf-8"))
    comment_prefix = slot_doc["comment_prefix"]

    errors: list[str] = []
    warnings: list[str] = []

    if len(c_lines) != len(b_lines):
        errors.append(f"Line count mismatch: B={len(b_lines)}, C={len(c_lines)}")
        return {"path": relpath, "ok": False, "errors": errors, "warnings": warnings}

    locked = slot_doc["locked_lines"]
    checks = [
        ("unchanged", locked["unchanged"]),
        ("imports", locked["imports"]),
        ("definitions", locked["definitions"]),
    ]
    for label, line_nums in checks:
        mismatches = [ln for ln in line_nums if c_lines[ln - 1] != b_lines[ln - 1]]
        if mismatches:
            sample = ", ".join(f"L{n}" for n in mismatches[:5])
            errors.append(f"{label} mismatch on {len(mismatches)} line(s): {sample}")

    non_comment_violations: list[int] = []
    empty_slots: list[str] = []
    for slot in slot_doc["slots"]:
        has_explanation = False
        has_real_code = any(
            not sl["code"].strip().startswith(comment_prefix) and sl["code"].strip() != ""
            for sl in slot["lines"]
        )
        for sl in slot["lines"]:
            ln = sl["line"]
            c_strip = c_lines[ln - 1].strip()
            if c_strip:
                has_explanation = True
                if not c_strip.startswith(comment_prefix):
                    non_comment_violations.append(ln)
        if has_real_code and not has_explanation:
            empty_slots.append(f"{slot['slot_id']}(L{slot['start_line']}-L{slot['end_line']})")

    if non_comment_violations:
        sample = ", ".join(f"L{n}" for n in non_comment_violations[:5])
        errors.append(
            f"Replaceable slot lines not commented with '{comment_prefix}': {sample}"
        )
    if empty_slots:
        warnings.append(f"Slots with no explanation text: {', '.join(empty_slots[:5])}")

    statement_line_violations: list[int] = []
    for slot in slot_doc["slots"]:
        for stmt in slot.get("logical_statements", []):
            if stmt["end"] <= stmt["start"]:
                continue
            for ln in range(stmt["start"] + 1, stmt["end"] + 1):
                if c_lines[ln - 1].strip():
                    statement_line_violations.append(ln)
    if statement_line_violations:
        sample = ", ".join(f"L{n}" for n in statement_line_violations[:5])
        errors.append(
            "Multi-line statements must carry one complete explanation on their "
            f"first line, continuation lines blank: {sample}"
        )

    return {
        "path": relpath,
        "ok": len(errors) == 0,
        "line_count": len(b_lines),
        "locked_unchanged": len(locked["unchanged"]),
        "locked_imports": len(locked["imports"]),
        "locked_definitions": len(locked["definitions"]),
        "slots_total": slot_doc["slot_count"],
        "replaceable_lines": slot_doc["replaceable_line_count"],
        "errors": errors,
        "warnings": warnings,
    }


def cmd_verify(args: argparse.Namespace) -> int:
    work_dir = Path(args.dir).resolve()
    manifest = json.loads((work_dir / "manifest.json").read_text(encoding="utf-8"))
    results: list[dict[str, Any]] = []
    all_ok = True
    for mf in manifest["files"]:
        if args.file and mf["path"] != args.file:
            continue
        res = verify_one_file(work_dir, mf)
        results.append(res)
        status_str = "PASS" if res["ok"] else "FAIL"
        print(
            f"[verify] {status_str} {res['path']} "
            f"(lines={res.get('line_count', '?')}, "
            f"defs={res.get('locked_definitions', 0)}, "
            f"imports={res.get('locked_imports', 0)}, "
            f"unchanged={res.get('locked_unchanged', 0)}, "
            f"slots={res.get('slots_total', 0)})"
        )
        for err in res.get("errors", []):
            print(f"         ERROR: {err}")
        for warn in res.get("warnings", []):
            print(f"         WARN : {warn}")
        if not res["ok"]:
            all_ok = False

    report = {"all_ok": all_ok, "files": results}
    (work_dir / "verify_report.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    return 0 if all_ok else 1


def _build_aligned_rows(
    a_lines: list[str],
    b_lines: list[str],
    c_lines: list[str],
    slot_doc: dict[str, Any],
) -> list[dict[str, Any]]:
    locked = slot_doc["locked_lines"]
    import_set = set(locked["imports"])
    def_set = set(locked["definitions"])
    unchanged_set = set(locked["unchanged"])
    blank_set = set(locked["blanks"])

    slot_by_line: dict[int, str] = {}
    for s in slot_doc["slots"]:
        for sl in s["lines"]:
            slot_by_line[sl["line"]] = s["slot_id"]

    def b_role(ln: int) -> str:
        if ln in def_set:
            return "def"
        if ln in import_set:
            return "import"
        if ln in unchanged_set:
            return "unchanged"
        if ln in blank_set:
            return "blank"
        if ln in slot_by_line:
            return "explained"
        return "other"

    rows: list[dict[str, Any]] = []
    for op in slot_doc["opcodes"]:
        tag = op["tag"]
        a_s, a_e = op["a_start"], op["a_end"]
        b_s, b_e = op["b_start"], op["b_end"]
        if tag == "equal":
            for k in range(op["a_len"]):
                aln = a_s + k
                bln = b_s + k
                rows.append(
                    {
                        "k": "eq",
                        "an": aln,
                        "a": a_lines[aln - 1],
                        "bn": bln,
                        "b": b_lines[bln - 1],
                        "c": c_lines[bln - 1] if bln <= len(c_lines) else "",
                        "r": b_role(bln),
                    }
                )
        elif tag == "delete":
            for k in range(op["a_len"]):
                aln = a_s + k
                rows.append(
                    {
                        "k": "del",
                        "an": aln,
                        "a": a_lines[aln - 1],
                        "bn": None,
                        "b": "",
                        "c": "",
                        "r": "gap",
                    }
                )
        elif tag == "insert":
            for k in range(op["b_len"]):
                bln = b_s + k
                rows.append(
                    {
                        "k": "ins",
                        "an": None,
                        "a": "",
                        "bn": bln,
                        "b": b_lines[bln - 1],
                        "c": c_lines[bln - 1] if bln <= len(c_lines) else "",
                        "r": b_role(bln),
                        "sid": slot_by_line.get(bln),
                    }
                )
        elif tag == "replace":
            n_max = max(op["a_len"], op["b_len"])
            for k in range(n_max):
                has_a = k < op["a_len"]
                has_b = k < op["b_len"]
                aln = (a_s + k) if has_a else None
                bln = (b_s + k) if has_b else None
                rows.append(
                    {
                        "k": "rep",
                        "an": aln,
                        "a": a_lines[aln - 1] if aln else "",
                        "bn": bln,
                        "b": b_lines[bln - 1] if bln else "",
                        "c": (c_lines[bln - 1] if bln and bln <= len(c_lines) else ""),
                        "r": b_role(bln) if bln else "gap",
                        "sid": slot_by_line.get(bln) if bln else None,
                    }
                )
    return rows


def cmd_render(args: argparse.Namespace) -> int:
    work_dir = Path(args.dir).resolve()
    manifest = json.loads((work_dir / "manifest.json").read_text(encoding="utf-8"))
    template_path = SCRIPT_DIR / "viewer_template.html"
    template = template_path.read_text(encoding="utf-8")

    files_payload: list[dict[str, Any]] = []
    for mf in manifest["files"]:
        c_path = work_dir / "C" / mf["path"]
        if not c_path.exists():
            continue
        a_lines = split_lines_keep_none((work_dir / "A" / mf["path"]).read_text(encoding="utf-8"))
        b_lines = split_lines_keep_none((work_dir / "B" / mf["path"]).read_text(encoding="utf-8"))
        c_lines = split_lines_keep_none(c_path.read_text(encoding="utf-8"))
        slot_doc = json.loads((work_dir / mf["slots_file"]).read_text(encoding="utf-8"))
        exp_path = work_dir / mf["explanation_file"]
        file_summary = ""
        if exp_path.exists():
            exp_doc = json.loads(exp_path.read_text(encoding="utf-8"))
            file_summary = exp_doc.get("file_summary", "")
        v_res = verify_one_file(work_dir, mf)
        rows = _build_aligned_rows(a_lines, b_lines, c_lines, slot_doc)

        files_payload.append(
            {
                "path": mf["path"],
                "status": mf["status"],
                "language": mf["language"],
                "comment_prefix": mf["comment_prefix"],
                "additions": mf["additions"],
                "deletions": mf["deletions"],
                "summary": file_summary,
                "verify": v_res,
                "symbols": slot_doc["symbols"],
                "rows": rows,
            }
        )

    # Show files with actual logic changes before pure import/export-only files (e.g. __init__.py)
    files_payload.sort(key=lambda item: (0 if item["verify"].get("slots_total", 0) > 0 else 1, -item["verify"].get("replaceable_lines", 0)))

    def write_html(target: Path, inline_mode: bool) -> None:
        payload = {
            "inlineMode": inline_mode,
            "title": args.title or manifest["meta"].get("title", "Code Companion 3-Pane Diff"),
            "meta": manifest["meta"],
            "files": files_payload,
        }
        # Prevent </script> injection inside JSON payload
        raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace(
            "</", "<\\/"
        )
        html = template.replace("__COMPANION_DATA__", raw_json)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(html, encoding="utf-8", newline="\n")
        size_kb = target.stat().st_size / 1024
        print(f"[render] Wrote {'inline' if inline_mode else 'standalone'} viewer: {target} ({size_kb:.1f} KB)")

    if args.bundle_out:
        bundle_path = Path(args.bundle_out).resolve()
        bundle_payload = {
            "schema": "code-companion/v1",
            "title": args.title or manifest["meta"].get("title", "Code Companion 3-Pane Diff"),
            "meta": manifest["meta"],
            "files": files_payload,
        }
        bundle_path.parent.mkdir(parents=True, exist_ok=True)
        bundle_path.write_text(
            json.dumps(bundle_payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        size_kb = bundle_path.stat().st_size / 1024
        print(f"[render] Wrote Orca plugin bundle: {bundle_path} ({size_kb:.1f} KB)")

    if args.out:
        write_html(Path(args.out).resolve(), inline_mode=False)
    if args.inline_out:
        write_html(Path(args.inline_out).resolve(), inline_mode=True)
    if not args.out and not args.inline_out and not args.bundle_out:
        write_html(work_dir / "viewer.html", inline_mode=False)
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    work_dir = Path(args.dir).resolve()
    manifest = json.loads((work_dir / "manifest.json").read_text(encoding="utf-8"))
    for mf in manifest["files"]:
        if args.file and mf["path"] != args.file:
            continue
        slot_doc = json.loads((work_dir / mf["slots_file"]).read_text(encoding="utf-8"))
        print(
            f"\n=== {mf['path']} [{mf['status']}] "
            f"lines={mf['b_line_count']} slots={slot_doc['slot_count']} "
            f"replaceable={slot_doc['replaceable_line_count']} ==="
        )
        for s in slot_doc["slots"]:
            enc = " > ".join(e["qualname"] for e in s["enclosing_symbols"]) or "<module>"
            rem_info = ""
            if s["a_removed"]:
                rem_preview = " | ".join(
                    f"A{x['line']}:{x['code'].strip()[:36]}" for x in s["a_removed"][:2]
                )
                if len(s["a_removed"]) > 2:
                    rem_preview += f" (+{len(s['a_removed']) - 2} more)"
                rem_info = f"  [replaces: {rem_preview}]"
            print(
                f"  {s['slot_id']:4s} L{s['start_line']}-L{s['end_line']} "
                f"(budget={s['line_budget']}) in {enc}{rem_info}"
            )
            if args.verbose:
                for sl in s["lines"]:
                    print(f"       {sl['line']:4d}: {sl['code']}")
    return 0


def cmd_deliver(args: argparse.Namespace) -> int:
    bundle_path = Path(args.bundle).resolve()
    if not bundle_path.exists():
        raise FileNotFoundError(f"Bundle not found: {bundle_path}")
    dest_name = args.name or bundle_path.name
    if not dest_name.endswith(".companion.json"):
        dest_name += ".companion.json"

    if args.ssh:
        wt = args.worktree_path.rstrip("/")
        prep_cmd = (
            f'WT="{wt}"; mkdir -p "$WT/.companion"; '
            f'EXCL=$(git -C "$WT" rev-parse --git-path info/exclude); '
            f'mkdir -p "$(dirname "$EXCL")"; '
            f'grep -qxF ".companion/" "$EXCL" 2>/dev/null || echo ".companion/" >> "$EXCL"; '
            f'echo "EXCL=$EXCL"'
        )
        print(run_cmd(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", args.ssh, prep_cmd]).strip())
        remote_dest = f"{wt}/.companion/{dest_name}"
        run_cmd(["scp", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", str(bundle_path), f"{args.ssh}:{remote_dest}"])
        check = run_cmd(
            ["ssh", "-o", "BatchMode=yes", args.ssh, f'git -C "{wt}" status --short -- .companion']
        ).strip()
        if check:
            print(f"[deliver] WARN: .companion appears in git status:\n{check}")
        print(f"[deliver] OK -> {args.ssh}:{remote_dest}")
    else:
        wt_path = Path(args.worktree_path).resolve()
        comp_dir = wt_path / ".companion"
        comp_dir.mkdir(parents=True, exist_ok=True)
        excl_raw = run_cmd(["git", "-C", str(wt_path), "rev-parse", "--git-path", "info/exclude"]).strip()
        excl_path = Path(excl_raw)
        if not excl_path.is_absolute():
            excl_path = (wt_path / excl_path).resolve()
        excl_path.parent.mkdir(parents=True, exist_ok=True)
        existing = excl_path.read_text(encoding="utf-8") if excl_path.exists() else ""
        if ".companion/" not in existing.splitlines():
            with excl_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write("\n.companion/\n")
        dest_path = comp_dir / dest_name
        dest_path.write_bytes(bundle_path.read_bytes())
        print(f"[deliver] OK -> {dest_path} (excluded via {excl_path})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="code-companion CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ext = sub.add_parser("extract", help="Extract Before/After files and compute AST-locked slots")
    p_ext.add_argument("--pr", type=int, help="GitHub PR number")
    p_ext.add_argument("--repo", help="GitHub repo owner/name")
    p_ext.add_argument("--commit", help="Local git commit SHA/ref")
    p_ext.add_argument("--range", help="Local git range base..head or base...head")
    p_ext.add_argument("--working-tree", action="store_true", help="Local git working tree diff")
    p_ext.add_argument("--staged", action="store_true", help="Use staged diff with --working-tree")
    p_ext.add_argument("--cwd", help="Local git repository path")
    p_ext.add_argument("--files", nargs="*", help="Optional path/glob filters")
    p_ext.add_argument("--out", required=True, help="Output workspace directory")

    p_ins = sub.add_parser("inspect", help="Print compact slot table for Agent explanation authoring")
    p_ins.add_argument("--dir", required=True, help="Workspace directory")
    p_ins.add_argument("--file", help="Inspect a single relative path")
    p_ins.add_argument("--verbose", action="store_true", help="Include source lines of each slot")

    p_asm = sub.add_parser("assemble", help="Assemble companion files C from Agent explanations")
    p_asm.add_argument("--dir", required=True, help="Workspace directory created by extract")
    p_asm.add_argument("--file", help="Assemble a single relative path")

    p_ver = sub.add_parser("verify", help="Verify line-alignment and structural invariants")
    p_ver.add_argument("--dir", required=True, help="Workspace directory")
    p_ver.add_argument("--file", help="Verify a single relative path")

    p_ren = sub.add_parser("render", help="Render 3-pane aligned HTML viewer and/or .companion.json bundle")
    p_ren.add_argument("--dir", required=True, help="Workspace directory")
    p_ren.add_argument("--out", help="Standalone HTML output path")
    p_ren.add_argument("--inline-out", help="Orca inline visual HTML output path (<512 KB, no 100vh)")
    p_ren.add_argument("--bundle-out", help="Orca plugin Custom Editor bundle output path (*.companion.json)")
    p_ren.add_argument("--title", help="Custom viewer title")

    p_del = sub.add_parser("deliver", help="Deliver a .companion.json bundle to a local or SSH worktree (.companion/)")
    p_del.add_argument("--bundle", required=True, help="Path to local *.companion.json bundle")
    p_del.add_argument("--worktree-path", required=True, help="Target worktree root path (local or remote)")
    p_del.add_argument("--ssh", help="Optional SSH host alias for remote worktree delivery")
    p_del.add_argument("--name", help="Optional target filename (defaults to bundle basename)")

    args = parser.parse_args()
    if args.cmd == "extract":
        return cmd_extract(args)
    if args.cmd == "inspect":
        return cmd_inspect(args)
    if args.cmd == "assemble":
        return cmd_assemble(args)
    if args.cmd == "verify":
        return cmd_verify(args)
    if args.cmd == "render":
        return cmd_render(args)
    if args.cmd == "deliver":
        return cmd_deliver(args)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
