"""Build the MEPS-HC records from AHRQ's codebooks and documentation and the Stata files.

Usage (under the memory cap):
    python build/build_records.py

Reads build/slice.yaml; for each release, the full-year consolidated file (table fyc) and the
office-based visits file (table ob): codebook text (data/interim/<file>cb.txt), documentation text
(data/interim/<file>doc.txt; pdftotext -layout of the PDFs in data/raw/) and data
(data/interim/<file>.dta, unzipped from data/raw/<file>dta.zip). Writes
metadata/releases/<release>/<table>/variables.jsonl, metadata/links.jsonl,
metadata/derived/scale_signature.jsonl and build/report.md.

Where each field comes from (STANDARD.md §3):
- label, codes and labels with their counts, ranges: the codebook (publisher)
- which codes are missing, and why: the documentation's table of reserved codes (publisher,
  section 2.2, Table 1); the types are read from its definitions
  (-15 in 2022, which that year's table omits, by its codebook label: rule meps_reserved_codes)
- which codes occur, availability counts, storage type: the data file
- valid ranges: the data (the codebook prints frequency bins); ages top-coded at 85, as the documentation says
- measure: build/slice.yaml (hand, Claude, Task 64), fyc variables; otherwise rule meps_variable_kind
- variable type: rule meps_variable_kind, from the name and the Source column of the documentation's
  appendix ("Constructed" is computed, a question number is a response); IMPFLAG flags the visits file's
  imputed expenditure variables
- links between years: rule meps_year_suffix, from AHRQ's naming convention (documentation
  section 2.4): a name ending in the year's two digits is the same item in the next year's file
  with the next year's digits, unless an alteration renames it with a new _Myy suffix; the two
  codebook entries are compared (pdt.diff), with the year itself masked, and every difference listed
- scale signatures: the shared library's rule (pdt.derived)
"""

import collections
import json
import re
from pathlib import Path

import pandas as pd
import pyreadstat
import yaml

try:
    from pdt.derived import scale_signatures
    from pdt.diff import compare_pair, relations as link_relations
except ImportError:
    import os
    import sys
    sys.path.insert(0, str(Path(os.environ.get("PDT", Path(__file__).resolve().parents[2] / "PublicDataToolkit"))
                           / "lib"))
    from pdt.derived import scale_signatures
    from pdt.diff import compare_pair, relations as link_relations

ROOT = Path(__file__).resolve().parents[1]
RAW = ROOT / "data" / "raw"
INTERIM = ROOT / "data" / "interim"
META = ROOT / "metadata"
DATASET = "meps"
RULE_VERSION = "0.2"

# ---------------------------------------------------------------- the documentation

# AHRQ's reserved codes (documentation section 2.2, Table 1), typed from their definitions.
RESERVED = {
    -1: (["inap"], "Inapplicable: question was not asked due to skip pattern"),
    -2: (["not_asked"], "Determined in previous round: not asked in this round because there was no change"),
    -7: (["refused"], "Refused"),
    -8: (["dk", "no_answer"], "Don't know: did not know, or the information could not be ascertained"),
    -10: (["not_available"], "Top coded: hourly wage or establishment size top-coded for confidentiality"),
    -15: (["other"], "Cannot be computed: value cannot be derived from data"),
}


def reserved_codes(doc_text):
    """The reserved codes the documentation's Table 1 lists, and its page."""
    i = doc_text.find("Reserved Code Values")
    j = doc_text.find("Codebook Format", i)
    table = doc_text[i:j]
    found = sorted({int(m) for m in re.findall(r"^\s*(-\d+)\s{2,}", table, re.M)})
    page = re.search(r"\b(C-\d+)\b", doc_text[i:i + 3000])
    return found, page.group(1) if page else None


# ---------------------------------------------------------------- the codebook

NAME = re.compile(r"^Name:\s+(\S+)\s*$")
FIELD = re.compile(r"^(Description|Format|Type|Start|End):\s+(.*?)\s*$")
NUM = r"-?\$?-?[\d,]*\.?\d+"
VALUE = re.compile(rf"^\s{{2,}}(?P<code>{NUM}(?:\s*-\s*{NUM})?)(?:\s+(?P<label>.*?))?\s{{2,}}(?P<unw>[\d,]+)\s+(?P<w>[\d,.]+)\s*$")
# Entries printed with only the unweighted column (the SAQ items, the weights, K6SUM42).
VALUE_UNWEIGHTED = re.compile(rf"^\s{{2,}}(?P<code>{NUM}(?:\s*-\s*{NUM})?)(?:\s+(?P<label>.*?))?\s{{2,}}(?P<unw>[\d,]+)\s*$")


def appendix_sources(doc_text, names):
    """The Source column of the documentation's appendix (A1): for each variable, where AHRQ says it comes from
    ("Constructed", "Assigned in sampling", "CAPI derived", "CP Section (Edited)", or question numbers such as
    "RE80, 650" and "SAQ Q9a")."""
    out = {}
    for line in doc_text.splitlines():
        parts = re.split(r"\s{2,}", line.strip())
        if len(parts) == 2 and parts[0] in names and parts[1].endswith(" Constructed"):
            parts = [parts[0], parts[1][:-len(" Constructed")], "Constructed"]
        if (len(parts) >= 3 and parts[0] in names and parts[0] not in out
                and not re.match(r"^[$\d(]", parts[-1])):        # not a row of a table of estimates
            out[parts[0]] = parts[-1]
    return out


QUESTION_SOURCE = re.compile(r"^(SAQ Q|[A-Z]{2}\s?\d)")
IDENTIFIERS = {"DUPERSID", "DUID", "PID", "EVNTIDX", "FFEEIDX"}
ADMINISTRATIVE = {"PANEL", "EVENTRN", "MPCELIG", "MPCDATA"}
TOP_CODED_85 = {"AGE{yy}X", "AGE53X", "AGELAST"}
# The self-administered questionnaire (SAQ): who was given it, in AHRQ's words (documentation, "Weights and
# Response Rates for the Self-Administered Questionnaire").
SAQ_ITEMS = {"ADNERV42", "ADHOPE42", "ADDPRS42", "ADPCFL42", "K6SUM42", "PHQ242"}
SAQ_ROUNDS = {"2022": "Panel 27 Round 2, Panel 26 Round 4, and Panel 24 Round 8",
              "2023": "Panel 27 Round 4 and Panel 28 Round 2",
              "2024": "Panel 28 Round 4 and Panel 29 Round 2"}
# AHRQ's sentence on -15 in the SAQ items, by year (documentation, the PSAQ section).
SAQ_MINUS_15 = {"2022": "When a gate question answer was left missing (-15), follow-up variable answers were left as reported.",
                "2023": "When a gate question answer was set to Cannot be Computed (-15), follow-up variable answers were left as reported.",
                "2024": "When a gate question answer was left missing (-15), follow-up variable answers were left as reported."}
# What AHRQ's documentation says a constructed score is (section on the SAQ's mental-health items).
DOC_DESCRIPTIONS = {
    "K6SUM42": "The index, called K6SUM42, is a summation of the values of the six variables above. The higher the value "
               "of K6SUM42, the greater the person's tendency towards psychological distress. [The six: ADNERV42, "
               "ADHOPE42, ADREST42, ADSAD42, ADEFRT42, ADWRTH42, each 0-4.]",
    "PHQ242": "PHQ242 is a summation of the values of the two variables above, with scores ranging from 0 through 6. The "
              "higher the value of PHQ242, the greater the person's tendency towards depression. [The two: ADINTR42 "
              "and ADDPRS42.]"}


def kind_of(name, template, source, label=""):
    """Rule meps_variable_kind: (variable_type, measure or None) from the name and the appendix's Source column.
    Weights (PERWT, SAQWT), VARSTR and VARPSU, the IDs assigned in sampling, panel and round, IMPFLAG; then
    "Constructed" is computed and a question number is a response. Other sources ("Assigned in sampling" for
    REGION, "CAPI derived", "CP Section (Edited)") give no type."""
    if re.match(r"^(PERWT|SAQWT)\d\dF$", name):
        return "weight", "weight"
    if name in ("VARSTR", "VARPSU"):
        return "design", "categorical"
    if name in IDENTIFIERS:
        return None, "identifier"
    if name == "IMPFLAG":
        return "imputation_flag", None
    if name in ADMINISTRATIVE:
        return "administrative", None
    if source == "Constructed":
        return "computed", None
    if source and QUESTION_SOURCE.match(source) and "EDITED" not in (label or "").upper():
        # AHRQ: "Names of edited variables end in an X and are described as such in the variable label"
        # (AGE24X, "(EDITED/IMPUTED)"): edited or imputed, not direct answers. SEX and HIBPDX end in X too.
        return "response", None
    return None, None


ROLE_OF_TYPE = {"weight": "weight", "design": "design", "imputation_flag": "flag", "computed": "recode",
                "administrative": "administrative", "response": "answer"}


def role_of(name, vtype, measure, source, label, hand_roles, template):
    """Rule meps_role: the record's role (STANDARD §4.1) from what the build knows. IDs are identifiers; the
    variable type gives weight, design, flag, recode (AHRQ's "Constructed"), administrative and answer (a question
    number); an edited or imputed variable (its label says so), one AHRQ derives from other variables or by the
    interview program ("CAPI derived", "CP Section (Edited)", or a list of variable names), is a recode; a
    variable assigned in sampling that isn't an ID (REGION) is observed. Anything else takes its role from
    build/slice.yaml's roles (hand). Returns (role, how): how is "rule" or "hand"."""
    if name in IDENTIFIERS or measure == "identifier":
        return "identifier", "rule"
    if vtype in ROLE_OF_TYPE:
        return ROLE_OF_TYPE[vtype], "rule"
    if "EDITED" in (label or "").upper() or (source and (source in ("CAPI derived", "CP Section (Edited)")
                                                         or re.match(r"^[A-Z]+\d*X?,", source))):
        return "recode", "rule"
    if source and source.lower() == "assigned in sampling":
        return "observed", "rule"
    if template in hand_roles:
        return hand_roles[template], "hand"
    return None, None


def parse_codebook(text):
    """{NAME: entry} from a MEPS codebook's per-variable listing."""
    lines = text.split("\n")
    entries, cur, page = {}, None, None
    for line in lines:
        line = line.replace("\f", "")
        mp = re.search(r"Page (\d+) of \d+", line)
        if mp:
            page = int(mp.group(1))
            continue
        m = NAME.match(line)
        if m:
            cur = {"name": m.group(1), "fields": {}, "values": [], "page": page}
            entries[cur["name"].upper()] = cur
            continue
        if cur is None:
            continue
        m = FIELD.match(line)
        if m:
            cur["fields"][m.group(1)] = m.group(2)
            continue
        if line.strip().startswith("Total:"):
            cur = None
            continue
        m = VALUE.match(line) or (VALUE_UNWEIGHTED.match(line) if cur.get("unweighted_only") else None)
        if "Unweighted" in line:
            cur["unweighted_only"] = "Weighted" not in line
            continue
        if m:
            raw = m.group("code").strip()
            rm = re.fullmatch(rf"({NUM})\s*-\s*({NUM})", raw)
            cur["values"].append({"code": f"{rm.group(1)} - {rm.group(2)}" if rm else raw,
                                  "label": (m.group("label") or "").strip(),
                                  "n": int(m.group("unw").replace(",", ""))})
    for e in entries.values():
        if e["page"] is not None:
            e["page"] += 1          # the footer ends the page before the entry's
    return entries


def code_value(code):
    """A code as printed, without dollar signs or thousands separators ("$1,246,195" -> 1246195)."""
    x = float(code.replace("$", "").replace(",", "")) if isinstance(code, str) else float(code)
    return int(x) if x.is_integer() else x


def as_range(code):
    """(low, high) for a printed range "A - B" (quantile bins print as "$813 - $2,954")."""
    m = re.fullmatch(r"(-?\$?-?[\d,]*\.?\d+) - (-?\$?-?[\d,]*\.?\d+)", code)
    return (code_value(m.group(1)), code_value(m.group(2))) if m else None


# ---------------------------------------------------------------- build

def build_record(release, table, entry, col, sources, reserved, doc_page, measure, spec, appendix, template, names):
    rec = {"dataset": DATASET, "release": release, "table": table, "name": entry["name"]}
    if entry["fields"].get("Description"):
        rec["label"] = entry["fields"]["Description"]
    present = col.dropna()
    num = pd.to_numeric(present, errors="coerce")
    rec["storage_type"] = ("string" if entry["fields"].get("Type", "").lower().startswith("char") or num.isna().any()
                           else "integer" if len(num) == 0 or (num % 1 == 0).all() else "float")
    if measure:
        rec["measure"] = measure
    values, ranges, report = [], [], []
    for v in entry["values"]:
        rng = as_range(v["code"])
        if rng:
            ranges.append(rng)
            continue
        code = code_value(v["code"])
        item = {"code": code, "label": v["label"], "kind": "valid", "n": v["n"]}
        if code == -15 and entry["name"] in SAQ_ITEMS and entry["name"] not in DOC_DESCRIPTIONS:
            # On an SAQ item (not the constructed scores), -15 marks an answer left missing.
            item["kind"], item["missing_types"] = "missing", ["no_answer"]
            item["origin"] = {"origin": "rule", "rule": "meps_reserved_codes", "rule_version": RULE_VERSION,
                              "source": sources["doc"],
                              "note": f"AHRQ, on the SAQ items: \"{SAQ_MINUS_15[release]}\" The rule reads -15 on an "
                                      "SAQ item as an answer that wasn't given (no_answer); on the constructed scores "
                                      "(K6SUM42, PHQ242) -15 means the score couldn't be computed."}
        elif code in RESERVED and code in reserved:
            item["kind"], item["missing_types"] = "missing", RESERVED[code][0]
        elif code == -15 and (v["label"] or "").upper() == "CANNOT BE COMPUTED":
            # The 2022 documentation's table of reserved codes omits -15, but the codebook labels it with the
            # table's own words, and the 2023 and 2024 tables define it.
            item["kind"], item["missing_types"] = "missing", RESERVED[code][0]
            item["origin"] = {"origin": "rule", "rule": "meps_reserved_codes", "rule_version": RULE_VERSION,
                              "note": "This year's table of reserved codes doesn't list -15; the codebook labels it "
                                      "\"CANNOT BE COMPUTED\", and the 2023 and 2024 tables define -15 so: "
                                      "\"Cannot be computed: value cannot be derived from data\"."}
        elif isinstance(code, int) and code < 0 and v["label"]:
            # A labeled negative code that this year's table of reserved codes doesn't list. (An
            # unlabeled negative value is a value: FAMINC23 lists a family income of -230.)
            item["kind"] = "unresolved"
            item["origin"] = {"origin": "rule", "rule": "meps_reserved_codes", "rule_version": RULE_VERSION,
                              "note": "A negative code the documentation's table of reserved codes doesn't list."}
            report.append(("unresolved", f"{release}/{table} `{entry['name']}` {code} {v['label']!r}"))
        values.append(item)
    if values:
        rec["values"] = values
    if ranges:
        # The codebook prints frequency bins ("0-4 AGE", "$1 - $812"), not a range; the record takes the range of
        # the values in the data that aren't listed codes (rule meps_range_from_data).
        # A single value the codebook breaks out without a label (0 in K6SUM42, TOTEXP24, PERWT24F) is a value in the
        # range, not a code.
        values = [v for v in values if v["kind"] != "valid" or (v["label"] or "").strip()]
        rec["values"] = values
        if not values:
            del rec["values"]
        listed_codes = {v["code"] for v in values}
        nums = [x for x in pd.to_numeric(col.dropna(), errors="coerce").dropna() if x not in listed_codes]
        lo, hi = (min(nums), max(nums)) if nums else (min(a for a, _ in ranges), max(b for _, b in ranges))
        rec["valid_range"] = {"min": int(lo) if float(lo).is_integer() else float(lo),
                              "max": int(hi) if float(hi).is_integer() else float(hi)}
        if template in TOP_CODED_85 and rec["valid_range"]["max"] == 85:
            rec["valid_range"]["top_coded"] = True
    counts = collections.Counter()
    if rec["storage_type"] != "string":
        for k, c in col.value_counts(dropna=False).items():
            counts["." if pd.isna(k) else code_value(k)] += int(c)
    else:
        counts = collections.Counter({k: int(c) for k, c in col.value_counts(dropna=False).items()})
    missing = {v["code"] for v in values if v["kind"] != "valid"}
    n = sum(c for k, c in counts.items() if k not in missing and k != "." and k != "")
    rec["availability"] = [{"wave": int(release), "n": n}] if n else []
    rec["source_location"] = {"source": sources["codebook"], "page": entry["page"]}
    fields = {"storage_type": {"origin": "rule", "rule": "storage_type_from_values", "rule_version": RULE_VERSION,
                               "source": sources["data"]},
              "availability": {"origin": "data_file", "source": sources["data"],
                               "note": "n counts the cases whose code isn't a reserved code."}}
    if measure:
        fields["measure"] = {"origin": "hand", "author": spec["author"], "date": spec["date"],
                             "note": "Chosen when the variables were selected (build/slice.yaml), from the codebook "
                                     "entry's codes and label; no other reason was recorded."}
    if entry["name"] in SAQ_ITEMS:
        # The rounds rotate each year, so they go in the plain text, not in the universe that releases are compared on.
        rec["universe"] = "[The SAQ] was to be completed by each adult (person aged 18 or older) in the family."
        rec["universe_plain"] = (f"Adults (18 and older) in the rounds that included the self-administered "
                                 f"questionnaire ({SAQ_ROUNDS[release]}). Everyone without a positive SAQ weight is -1: "
                                 "children, and adults who weren't eligible or didn't complete it (SAQELIG, not in "
                                 "pdt-meps, says who was eligible)")
        fields["universe"] = {"origin": "publisher", "source": sources["doc"],
                              "location": "Weights and Response Rates for the Self-Administered Questionnaire"}
        fields["universe_plain"] = {"origin": "publisher", "source": sources["doc"],
                                    "note": "AHRQ: \"For persons who are not assigned a positive PSAQ weight, the PSAQ "
                                            "variables are recoded to Inapplicable (-1).\""}
    if entry["name"] in DOC_DESCRIPTIONS:
        rec["description"] = DOC_DESCRIPTIONS[entry["name"]]
        fields["description"] = {"origin": "publisher", "source": sources["doc"],
                                 "note": "AHRQ's text; the names in brackets are the variables it lists just before."}
    vtype, kind_measure = kind_of(entry["name"], template, appendix.get(entry["name"]), rec.get("label"))
    kind_note = {"origin": "rule", "rule": "meps_variable_kind", "rule_version": RULE_VERSION, "source": sources["doc"],
                 "note": "From the name (PERWT and SAQWT weights, VARSTR and VARPSU, IDs, panel and round, IMPFLAG) "
                         "and the Source column of the documentation's appendix: \"Constructed\" is computed, a "
                         "question number is a response."
                         + (f" Source: \"{appendix[entry['name']]}\"." if entry["name"] in appendix else "")}
    if vtype:
        rec["variable_type"] = vtype
        fields["variable_type"] = kind_note
    if kind_measure and not measure:
        rec["measure"] = kind_measure
        fields["measure"] = kind_note
    role, how = role_of(entry["name"], vtype, rec.get("measure"), appendix.get(entry["name"]), rec.get("label"),
                        spec.get("roles") or {}, template)
    if role:
        rec["role"] = role
        fields["role"] = ({"origin": "rule", "rule": "meps_role", "rule_version": RULE_VERSION, "source": sources["doc"],
                           "note": "From the ID list, the variable type, the label (edited or imputed) and the Source "
                                   "column of the documentation's appendix."
                                   + (f" Source: \"{appendix[entry['name']]}\"." if entry["name"] in appendix else "")}
                          if how == "rule" else
                          {"origin": "hand", "author": spec["roles_author"], "date": spec["roles_date"],
                           "note": spec["roles_notes"].get(template, "")})
    if vtype == "imputation_flag":
        yy = f"{int(release) % 100:02d}"
        rec["flag_for"] = [n for n in names if re.match(rf"^OB[A-Z]{{2}}{yy}X$", n)]
        fields["flag_for"] = {"origin": "publisher", "source": sources["doc"],
                              "note": "AHRQ: \"IMPFLAG is a six-category variable that indicates whether the event "
                                      "contains complete HC or MPC data, was fully or partially imputed\"; the "
                                      "appendix lists the imputed expenditure variables it covers."}
    if "valid_range" in rec:
        fields["valid_range"] = {"origin": "data_file", "source": sources["data"],
                                 "note": "The smallest and largest values in the data, apart from listed codes; the "
                                         "codebook prints frequency bins, not a range."
                                         + (" AHRQ: ages were \"top-coded at 85 years of age\"."
                                            if rec["valid_range"].get("top_coded") else "")}
    rec["provenance"] = {"record": {"origin": "publisher", "source": sources["codebook"],
                                    "location": f"p. {entry['page']}"}, "fields": fields}
    if missing:
        rec["provenance"]["codes"] = {"origin": "publisher", "source": sources["doc"],
                                      "location": f"section 2.2, Table 1 (p. {doc_page})",
                                      "note": "AHRQ's reserved codes, typed from the table's definitions: "
                                              + "; ".join(f"{c} {RESERVED[c][1]}" for c in reserved if c in RESERVED)}
    # C4 and C5, for variables whose codebook lists their values.
    if entry["values"] and rec["storage_type"] != "string":
        listed = {code_value(v["code"]) for v in entry["values"] if not as_range(v["code"])}
        extra = [(k, c) for k, c in counts.items()
                 if k not in listed and not (k != "." and any(a <= k <= b for a, b in ranges))]
        if extra:
            report.append(("undocumented", f"{release}/{table} `{entry['name']}`: {len(extra)} codes not in the "
                                           f"codebook, e.g. {sorted(extra, key=str)[:5]}"))
        for v in entry["values"]:
            rng = as_range(v["code"])
            got = (sum(c for k, c in counts.items() if k != "." and rng[0] <= k <= rng[1] and k not in listed)
                   if rng else counts.get(code_value(v["code"]), 0))
            if got != v["n"]:
                report.append(("counts", f"{release}/{table} `{entry['name']}` {v['code']}: codebook {v['n']}, data {got}"))
    return rec, report


def stem(name, year):
    """Rule meps_year_suffix: the name with this year's two digits replaced by {yy}, where they end it
    (TOTEXP24, PERWT24F, OBXP24X) or come just before a final X or F."""
    yy = f"{year % 100:02d}"
    return re.sub(rf"(?<=[A-Z]){yy}(?=[XF]?$)", "{yy}", name)


def main():
    spec = yaml.safe_load((ROOT / "build" / "slice.yaml").read_text())
    report, coverage, records = [], [], collections.defaultdict(list)
    for release, rel in spec["releases"].items():
        yy = f"{int(release) % 100:02d}"
        for table in ("fyc", "ob"):
            f = rel[table]
            sources = {"codebook": f"meps-{release}-{table}-codebook", "doc": f"meps-{release}-{table}-doc",
                       "data": f"meps-{release}-{table}-data"}
            entries = parse_codebook((INTERIM / f"{f}cb.txt").read_text())
            doc_text = (INTERIM / f"{f}doc.txt").read_text()
            reserved, doc_page = reserved_codes(doc_text)
            _, meta = pyreadstat.read_dta(str(INTERIM / f"{f}.dta"), metadataonly=True)
            cols = {c.upper(): c for c in meta.column_names}
            coverage.append(f"- {release}/{table} ({f}): {meta.number_rows:,} rows, {len(cols)} columns, "
                            f"{len(entries)} codebook entries; in the data only: {sorted(set(cols) - set(entries))[:8]}; "
                            f"in the codebook only: {sorted(set(entries) - set(cols))[:8]}; reserved codes {reserved}")
            if table == "fyc":
                wanted = {t.replace("{yy}", yy).upper(): m for t, m in spec["fyc_variables"].items()}
                template = {t.replace("{yy}", yy).upper(): t for t in spec["fyc_variables"]}
            else:
                wanted = {n: None for n in cols}
                template = {n: stem(n, int(release)) for n in cols}
            appendix = appendix_sources(doc_text, set(wanted))
            missing = sorted(set(wanted) - set(cols))
            if missing:
                report.append(("coverage", f"{release}/{table}: slice names not in the data: {missing}"))
            use = [cols[n] for n in wanted if n in cols]
            frame, _ = pyreadstat.read_dta(str(INTERIM / f"{f}.dta"), usecols=use)
            for c in use:
                e = entries.get(c.upper())
                if e is None:
                    report.append(("coverage", f"{release}/{table} `{c}`: no codebook entry"))
                    continue
                rec, rep = build_record(release, table, e, frame[c], sources, reserved, doc_page,
                                        wanted[c.upper()], spec, appendix, template[c.upper()],
                                        [n.upper() for n in use])
                records[(release, table)].append(rec)
                report += rep
            write_jsonl(META / "releases" / release / table / "variables.jsonl", records[(release, table)])
            del frame
    links = year_links(records, spec)
    write_jsonl(META / "links.jsonl", links)
    write_jsonl(META / "derived" / "scale_signature.jsonl",
                scale_signatures([r for rs in records.values() for r in rs], per_release=True))
    write_report(records, links, coverage, report)
    print(f"{sum(len(v) for v in records.values())} records, {len(links)} links; see build/report.md")


def masked(rec, year):
    """The record with its year written as YYYY or YY in the label and code labels ("TOTAL HEALTH CARE EXP 24",
    "AGE AS OF 12/31/24"), so the comparison doesn't count the year itself as a change."""
    yy = f"{year % 100:02d}"
    def m(text):
        return re.sub(rf"\b{year}\b", "YYYY", re.sub(rf"(?<![0-9]){yy}(?![0-9])", "YY", text)) if text else text
    out = dict(rec, label=m(rec.get("label")))
    if rec.get("values"):
        out["values"] = [dict(v, label=m(v.get("label"))) for v in rec["values"]]
    return out


def year_links(records, spec):
    releases = sorted(spec["releases"])
    links = []
    for a, b in zip(releases, releases[1:]):
        for table in ("fyc", "ob"):
            by_stem_a = {stem(r["name"], int(a)): r["name"] for r in records[(a, table)]}
            recs_a = {r["name"]: r for r in records[(a, table)]}
            for r in records[(b, table)]:
                s = stem(r["name"], int(b))
                if s in by_stem_a:
                    old = by_stem_a[s]
                    rel = link_relations(compare_pair(masked(recs_a[old], int(a)), masked(r, int(b))))
                    if old != r["name"]:
                        rel = rel + ["renamed"]
                    links.append({
                        "from": {"release": a, "table": table, "name": old},
                        "to": {"release": b, "table": table, "name": r["name"]},
                        "relations": rel,
                        "origin": {"origin": "rule", "rule": "meps_year_suffix", "rule_version": RULE_VERSION,
                                   "source": f"meps-{b}-{table}-doc",
                                   "note": "AHRQ's naming (documentation section 2.4): names ending in the year's "
                                           "two digits give the status as of December 31 of that year (TOTEXP24), and "
                                           "AHRQ appends _Myy to a name when the variable's collection, universe or "
                                           "categories were altered. AHRQ doesn't say that two years' variables are "
                                           "the same item; this rule links a variable to the one in the next year's "
                                           "file whose name is the same or differs only in the year's digits, then "
                                           "compares the two codebook entries (label, codes and their labels, range, "
                                           "who is included) and lists every difference as a change. A name with a "
                                           "new _Myy suffix doesn't match, so altered variables aren't linked."}})
    return links


def write_jsonl(path, items):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for r in items:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def write_report(records, links, coverage, report):
    by = collections.defaultdict(list)
    for kind, line in report:
        by[kind].append(line)
    lines = ["# Build report: meps", "", "Generated by `build/build_records.py`. Do not edit.", "",
             *[f"- {rel}/{tab}: {len(v)} records" for (rel, tab), v in sorted(records.items())],
             f"- Links: {len(links)}", "", "## C3: coverage", "", *coverage, *[f"- {x}" for x in by["coverage"]], ""]
    for kind, title in [("undocumented", "C4: codes in the data that the codebook doesn't list"),
                        ("counts", "C5: codebook counts vs the data"),
                        ("unresolved", "Negative codes not in the reserved-code table")]:
        lines += [f"## {title}", "", *([f"- {x}" for x in by[kind]] or ["None."]), ""]
    (ROOT / "build" / "report.md").write_text("\n".join(lines))


if __name__ == "__main__":
    main()
