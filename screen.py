"""Evidence intake QA for fictional Disposal at Sea handoffs; never a permit decision."""
import argparse
import html
import json
import re
import sys
from pathlib import Path

SLOTS = {
    "scope": "Intake coordinator",
    "material_inventory": "Field lead",
    "sampling_record": "Field lead",
    "lab_summary": "Laboratory liaison",
    "site_plan": "Project coordinator",
}
MAX_INPUT_BYTES = 1_000_000
CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,79}")
RANK = {"blocker": 0, "missing": 1, "review": 2}
STAGES = {
    "blocked": "Blocked: resolve conflicting evidence",
    "incomplete": "Incomplete: collect or check evidence",
    "ready_for_review": "Ready for human review",
}


class InputError(ValueError):
    """A syntactically invalid intake, separate from a valid but incomplete case."""


def reject_duplicates(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise InputError(f"Duplicate JSON property: {key}")
        result[key] = value
    return result


def reject_constant(value):
    raise InputError(f"Invalid JSON constant: {value}")


def require_object(obj, keys, name, optional=()):
    if not isinstance(obj, dict):
        raise InputError(f"{name}: expected an object")
    unknown = set(obj) - set(keys) - set(optional)
    if unknown:
        raise InputError(f"{name}: unknown fields: {', '.join(sorted(unknown))}")
    missing = set(keys) - set(obj)
    if missing:
        raise InputError(f"{name}: missing fields: {', '.join(sorted(missing))}")


def require_token(value, name):
    if not isinstance(value, str) or not CODE.fullmatch(value):
        raise InputError(f"{name}: expected 1–80 letters, digits, dots, underscores or dashes")


def require_label(value, name):
    if not isinstance(value, str) or not value.strip() or len(value) > 160:
        raise InputError(f"{name}: expected non-empty text up to 160 characters")


def load_case(path):
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_INPUT_BYTES + 1)
    except OSError as err:
        raise InputError(str(err)) from err
    if len(raw) > MAX_INPUT_BYTES:
        raise InputError(f"Input exceeds {MAX_INPUT_BYTES:,} bytes")
    try:
        case = json.loads(raw.decode("utf-8"), object_pairs_hook=reject_duplicates,
                          parse_constant=reject_constant)
    except (json.JSONDecodeError, UnicodeError, RecursionError) as err:
        raise InputError(f"Unreadable UTF-8 JSON: {err}") from err
    validate(case)
    return case


def validate(case):
    require_object(case, ("case_id", "site_label", "expected_site_ref", "synthetic", "evidence"), "case")
    require_token(case["case_id"], "case_id")
    require_label(case["site_label"], "site_label")
    require_token(case["expected_site_ref"], "expected_site_ref")
    if case["synthetic"] is not True:
        raise InputError("Only explicitly synthetic demo data is accepted")
    records = case["evidence"]
    if not isinstance(records, list) or len(records) > 100:
        raise InputError("evidence: expected an array of at most 100 records")
    for i, record in enumerate(records):
        name = f"evidence[{i}]"
        require_object(record, ("kind", "ref", "revision", "site_ref"), name, ("sample_batch",))
        if not isinstance(record["kind"], str) or record["kind"] not in SLOTS:
            raise InputError(f"{name}.kind: expected one of {', '.join(SLOTS)}")
        for key in ("ref", "site_ref"):
            require_token(record[key], f"{name}.{key}")
        if type(record["revision"]) is not int or not (1 <= record["revision"] <= 999):
            raise InputError(f"{name}.revision: expected an integer from 1–999")
        if "sample_batch" in record:
            if record["kind"] not in {"sampling_record", "lab_summary"}:
                raise InputError(f"{name}.sample_batch is not valid for {record['kind']}")
            require_token(record["sample_batch"], f"{name}.sample_batch")


def assess(case):
    validate(case)
    records = {slot: [] for slot in SLOTS}
    counts = {}
    for row in case["evidence"]:
        records[row["kind"]].append(row)
        counts[row["ref"]] = counts.get(row["ref"], 0) + 1
    findings = []

    def add(level, code, slot, description, action, refs=()):
        findings.append(dict(level=level, code=code, slot=slot, description=description,
                             action=action, refs=sorted(set(refs)), owner=SLOTS[slot]))

    slot_states = {}
    for slot, rows in records.items():
        slot_states[slot] = "listed" if rows else "missing"
        if not rows:
            add("missing", "MISSING_ARTIFACT", slot, f"No {slot.replace('_', ' ')} was listed.",
                "Add the document reference and confirm its site identifier.")
            continue
        if len(rows) > 1:
            add("blocker", "MULTIPLE_ARTIFACTS", slot, "More than one document is listed for this evidence slot.",
                "Confirm the authoritative document and retain superseded copies outside this intake.",
                (row["ref"] for row in rows))
        for row in rows:
            refs = [row["ref"]]
            if counts[row["ref"]] > 1:
                add("blocker", "REUSED_REFERENCE", slot, f"Document reference {row['ref']} appears more than once.",
                    "Verify document identities and remove duplicated entries.", refs)
            if row["site_ref"] != case["expected_site_ref"]:
                add("blocker", "SITE_MISMATCH", slot,
                    f"Document lists {row['site_ref']}; intake expects {case['expected_site_ref']}.",
                    "Reconcile the site labels against the original source and replace the record if needed.", refs)
            if slot in {"sampling_record", "lab_summary"} and "sample_batch" not in row:
                add("missing", "MISSING_BATCH", slot, "Sample batch identifier was not entered.",
                    "Enter the batch identifier from the original document.", refs)
    field, lab = records["sampling_record"], records["lab_summary"]
    if len(field) == len(lab) == 1 and "sample_batch" in field[0] and "sample_batch" in lab[0]:
        if field[0]["sample_batch"] != lab[0]["sample_batch"]:
            add("blocker", "BATCH_MISMATCH", "lab_summary",
                f"Field record lists {field[0]['sample_batch']}; lab summary lists {lab[0]['sample_batch']}.",
                "Confirm chain of custody with the field lead and identify the matching lab summary.",
                [field[0]["ref"], lab[0]["ref"]])
    for slot in SLOTS:
        levels = [f["level"] for f in findings if f["slot"] == slot]
        if "blocker" in levels:
            slot_states[slot] = "conflicting"
        elif levels and slot_states[slot] == "listed":
            slot_states[slot] = "check required"
    add("review", "VERIFY_ORIGINALS", "scope", "Listed documents have not been independently verified.",
        "Open the originals, confirm applicability and lead the technical or regulatory review separately.")
    findings.sort(key=lambda f: (RANK[f["level"]], f["slot"], f["code"], f["refs"], f["description"]))
    status = "blocked" if any(x["level"] == "blocker" for x in findings) else (
        "incomplete" if any(x["level"] == "missing" for x in findings) else "ready_for_review"
    )
    return dict(case_id=case["case_id"], site_label=case["site_label"], status=status, synthetic=True,
                evidence_slots=slot_states, findings=findings)


def report(results):
    esc = lambda v: html.escape(str(v), quote=True)
    sections = []
    for i, row in enumerate(results, start=1):
        slots = "".join(f"<li><b>{esc(slot.replace('_', ' ').title())}</b>: {esc(state)}</li>"
                        for slot, state in row["evidence_slots"].items())
        items = "".join(
            f"<tr><td><span class='{esc(f['level'])}'>{esc(f['level'].title())}</span></td>"
            f"<td><b>{esc(f['slot'].replace('_', ' ').title())}</b><br>{esc(f['description'])}"
            f"<br><small>{esc(f['code'])} {esc(' · '.join(f['refs']))}</small></td>"
            f"<td>{esc(f['action'])}<br><small>Owner: {esc(f['owner'])}</small></td></tr>"
            for f in row["findings"]
        )
        sections.append(f"<section><header><span>CASE {i:02d} / {esc(row['case_id'])}</span>"
                        f"<h2>{esc(row['site_label'])}</h2>"
                        f"<p class='{esc(row['status'])}'>{esc(STAGES[row['status']])}</p></header>"
                        f"<details open><summary>Evidence inventory</summary><ul>{slots}</ul></details>"
                        f"<div class='tablewrap'><table><caption>Prioritized handoff checklist</caption><thead><tr>"
                        f"<th scope='col'>Priority</th><th scope='col'>Finding</th><th scope='col'>Next action</th>"
                        f"</tr></thead><tbody>{items}</tbody></table></div></section>")
    return """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Disposal at Sea | Evidence Intake QA</title><style>
:root{color-scheme:light;--ink:#132837;--muted:#445a69;--line:#cddbe1;--paper:#f3f7f8}*{box-sizing:border-box}
body{margin:0;color:var(--ink);background:var(--paper);font:16px/1.5 system-ui,sans-serif}
main{max-width:1080px;padding:1.5rem;margin:auto}.hero{background:#123444;color:#fff;padding:2rem;border-radius:1rem}
h1,h2{margin:.25rem 0;line-height:1.15}h1{font-size:clamp(2rem,5vw,3.4rem)}.hero p{max-width:58ch}
section{padding:1.5rem;margin-top:1.5rem;background:white;border:1px solid var(--line);border-radius:1rem}
header span, small{color:var(--muted)}header span{font-size:.75rem;letter-spacing:.09em}
header p,td span{display:inline-block;border-radius:.35rem;padding:.12rem .5rem;font-weight:700}
.blocker,.blocked{background:#ffe3e3;color:#801e21}.missing,.incomplete{background:#fff0cb;color:#633d00}
.review,.ready_for_review{background:#d9f4ec;color:#104b3f}
summary{cursor:pointer;font-weight:600}.tablewrap{overflow-x:auto}
table{border-collapse:collapse;width:100%;text-align:left;min-width:62ch}
caption{text-align:left;font-weight:700;margin:.8rem 0 .4rem}th,td{border-top:1px solid var(--line);padding:.55rem;vertical-align:top}
footer{margin-top:1.5rem;color:var(--muted)}
</style></head><body><main><div class="hero"><strong>FICTIONAL PORTFOLIO DEMO</strong>
<h1>Disposal at Sea<br>Evidence Intake QA</h1>
<p>Put missing records and contradictions in front of the right reviewer. No finding estimates suitability, confirms compliance, or issues a permit.</p></div>""" + "".join(sections) + """<footer>
The sample artifacts, site identifiers and situations are fictional. This project checks intake metadata only.</footer></main></body></html>
"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cases", nargs="+", type=Path, help="Synthetic case JSON files")
    parser.add_argument("--html", type=Path, help="Write a standalone HTML report")
    args = parser.parse_args(argv)
    try:
        rows = [assess(load_case(path)) for path in args.cases]
        if args.html:
            args.html.write_text(report(rows), encoding="utf-8")
        else:
            print(json.dumps(rows, indent=2, ensure_ascii=False))
    except (InputError, OSError) as err:
        print(f"Intake error: {err}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
