"""Makes the demo content: DITA for 100 invented products in 10 families. Nothing here is real vendor documentation.

Three files are broken on purpose (see BROKEN) to prove the quarantine works.
"""
from __future__ import annotations

import random
from pathlib import Path

import yaml

FAMILIES = {
    "nx": "NX", "teamcenter": "Teamcenter", "polarion": "Polarion", "opcenter": "Opcenter", "simcenter": "Simcenter",
    "tecnomatix": "Tecnomatix", "solidedge": "Solid Edge", "designcenter": "Designcenter", "capital": "Capital", "mendix": "Mendix",
}
MODULES = ["Core", "Studio", "Integration", "Reporting", "Viewer", "Automation", "Admin", "Exchange", "Analytics", "Mobile"]
COMPONENTS = ["License Service", "Data Bridge", "Session Manager", "Render Engine", "Sync Agent", "Index Worker",
              "Auth Gateway", "File Cache", "Job Queue", "Schema Registry"]
CAUSES = [
    ("the {c} certificate no longer matches the server after an upgrade", ["Stop the {c}.", "Import the new server certificate into the {c} trust store.", "Start the {c} and check its status page."]),
    ("the {c} cache holds records from the previous release", ["Close all {p} sessions.", "Clear the {c} cache folder.", "Restart {p} and reload the workspace."]),
    ("the {c} runs out of memory on large assemblies", ["Open the {c} settings.", "Raise the memory limit to 8 GB.", "Restart the {c} and repeat the operation."]),
    ("the {c} schema version is older than the client", ["Back up the {c} database.", "Run the schema upgrade tool for the {c}.", "Confirm that both versions match."]),
]
BROKEN = {"tecnomatix-automation": "conref", "capital-integration": "xml", "mendix-viewer": "keyref"}
HERO = "nx-integration"  # used in the demo question
HEAD = '<?xml version="1.0" encoding="UTF-8"?>\n'


def pid(fam: str, mod: str) -> str:
    return f"{fam}-{mod.lower()}"


def code(fam: str, i: int, n: int) -> str:
    return f"{fam[:3].upper()}-{(i + 1) * 100 + n}"


def write_config(root: Path) -> None:
    fams = {f: {"index": f"plm-{f}", "chunking": {"max_words": 300, "task": "keep_steps", "table": "keep_whole"},
                "groups": ["plm-support"] if f != "capital" else ["plm-support-restricted"]} for f in FAMILIES}
    prods = [{"id": pid(f, m), "name": f"{n} {m}", "family": f, "releases": ["2312", "2406"], "languages": ["en"], "enabled": True}
             for f, n in FAMILIES.items() for m in MODULES]
    (root / "config/families.yaml").write_text(
        "# One search index per family. A chunking change rebuilds that family only.\n# groups: who may see this family's content.\n"
        + yaml.safe_dump(fams, sort_keys=False), encoding="utf-8")
    lines = ["# One row per product. Add a row to add a product; no code change needed."]
    lines += ["- " + yaml.safe_dump(p, default_flow_style=True, sort_keys=False, width=999).strip() for p in prods]
    (root / "config/products.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")


def topic(kind: str, tid: str, title: str, body: str, meta: str = "", attrs: str = "") -> str:
    tag = {"concept": "conbody", "task": "taskbody", "reference": "refbody", "troubleshooting": "troublebody"}[kind]
    prolog = f"<prolog><metadata>{meta}</metadata></prolog>" if meta else ""
    return f'{HEAD}<{kind} id="{tid}"{attrs}><title>{title}</title>{prolog}<{tag}>{body}</{tag}></{kind}>\n'


def product_files(fam: str, i: int, mod: str) -> dict[str, str]:
    name, p = FAMILIES[fam], pid(fam, mod)
    full = f"{name} {mod}"
    rng = random.Random(p)
    comps = rng.sample(COMPONENTS, 4)
    if p == HERO:
        comps = ["Data Bridge", "Auth Gateway", "Session Manager", "File Cache"]
    note = '<note conref="../shared/warnings.dita#warnings/backup"/>'
    if BROKEN.get(p) == "conref":
        note = '<note conref="../shared/warnings.dita#warnings/no_such_id"/>'
    key = "product-name" if BROKEN.get(p) != "keyref" else "missing-key"
    out = {
        "overview.dita": topic("concept", "overview", f"About {full}",
            f'<p><ph keyref="{key}"/> is the {mod.lower()} module of {name}. It uses the {comps[0]} and the {comps[1]}.</p>'
            f'<p audience="internal">Internal note: do not publish.</p>'
            f"<section><title>Main parts</title><ul>{''.join(f'<li>{c}</li>' for c in comps)}</ul></section>"),
        "install.dita": topic("task", "install", f"Install {full}",
            f'<prereq>{note}</prereq><steps><step><cmd>Download the <ph keyref="product-name"/> package.</cmd></step>'
            f'<step><cmd>Run the installer as an administrator.</cmd></step><step platform="windows"><cmd>Register the {comps[2]} as a Windows service.</cmd></step>'
            f"<step><cmd>Start the {comps[0]} and sign in.</cmd></step></steps><result><p>{full} is ready to use.</p></result>"),
        "parts.dita": topic("reference", "parts", f"{full} components and dependencies",
            "<section><title>Dependencies</title><simpletable outputclass=\"dependencies\"><sthead><stentry>Component</stentry><stentry>Depends on</stentry></sthead>"
            + "".join(f"<strow><stentry>{a}</stentry><stentry>{b}</stentry></strow>" for a, b in zip(comps[1:], comps)) + "</simpletable></section>"),
        "compat.dita": topic("reference", "compat", f"{full} supported releases",
            "<section><simpletable outputclass=\"compatibility\"><sthead><stentry>Release</stentry><stentry>Works with</stentry></sthead>"
            f"<strow><stentry>2312</stentry><stentry>{name} 2312</stentry></strow><strow><stentry>2406</stentry><stentry>{name} 2406 and 2312</stentry></strow></simpletable></section>"),
    }
    for n in (1, 2):
        cause, steps = CAUSES[(i + n) % 4] if p != HERO else CAUSES[(n - 1) * 3]
        c, ec = comps[n - 1], code(fam, i, n)
        out[f"error_{n}.dita"] = topic("troubleshooting", f"error_{n}", f"{full} stops with error {ec}",
            f"<condition><p>{full} closes or stops responding and the log shows {ec}.</p></condition>"
            f"<troubleSolution><cause><p>This happens because {cause.format(c=c, p=full)}.</p></cause>"
            f"<remedy><steps>{''.join(f'<step><cmd>{s.format(c=c, p=full)}</cmd></step>' for s in steps)}</steps></remedy></troubleSolution>",
            meta=f'<othermeta name="error-code" content="{ec}"/><othermeta name="component" content="{c}"/>')
    if BROKEN.get(p) == "xml":
        out["install.dita"] = out["install.dita"].replace("</steps>", "")
    for rel in ("2312", "2406"):
        out[f"{p}_{rel}.ditamap"] = (
            f'{HEAD}<map id="{p}"><title>{full} User Guide</title><topicmeta><othermeta name="release" content="{rel}"/></topicmeta>'
            f'<keydef keys="product-name"><topicmeta><keywords><keyword>{full}</keyword></keywords></topicmeta></keydef>'
            '<topicref href="overview.dita"><topicref href="parts.dita"/><topicref href="compat.dita"/></topicref>'
            '<topicref href="install.dita"/><topichead navtitle="Troubleshooting"><topicref href="error_1.dita"/><topicref href="error_2.dita"/></topichead>'
            f'<topicref href="../shared/license.dita"/><topicref href="../shared/support_{fam}.dita"/>'
            '<reltable><relrow><relcell><topicref href="install.dita"/></relcell><relcell><topicref href="error_1.dita"/></relcell></relrow></reltable></map>\n')
    out[f"{p}.ditaval"] = f'{HEAD}<val><prop action="exclude" att="audience" val="internal"/></val>\n'
    return out


def shared_files() -> dict[str, str]:
    out = {
        "warnings.dita": topic("concept", "warnings", "Warnings", '<note id="backup" type="important">Back up your data before you continue.</note>'),
        "license.dita": topic("task", "license", "Connect to the license server",
            "<steps><step><cmd>Open the license settings.</cmd></step><step><cmd>Enter the license server host and port.</cmd></step>"
            "<step><cmd>Select Test connection.</cmd></step></steps><result><p>The status changes to Connected.</p></result>"),
    }
    for f, n in FAMILIES.items():
        out[f"support_{f}.dita"] = topic("concept", f"support_{f}", f"Collect {n} logs for support",
            f"<p>Attach the {n} system log and the crash report. Remove passwords before you send a log.</p>")
    return out


def write_raw(raw: Path) -> int:
    n = 0
    trees = {"shared": shared_files()}
    for fam in FAMILIES:
        for i, mod in enumerate(MODULES):
            trees[pid(fam, mod)] = product_files(fam, i, mod)
    for d, files in trees.items():
        (raw / d).mkdir(parents=True, exist_ok=True)
        for name, text in files.items():
            (raw / d / name).write_text(text, encoding="utf-8")
            n += 1
    return n


def sites() -> list[tuple]:
    """(site, country, tenant, product, release) - who runs what. Read through Ontop."""
    rng = random.Random(7)
    names = [("Pune Plant", "India"), ("Stuttgart Plant", "Germany"), ("Detroit Tech Center", "USA"), ("Nagoya Works", "Japan"),
             ("Lyon Aero Site", "France"), ("Birmingham Hub", "UK"), ("Chennai Design Office", "India"), ("Turin Lab", "Italy")]
    prods = [pid(f, m) for f in FAMILIES for m in MODULES]
    rows = [(s, c, "demo", p, rng.choice(["2312", "2406"])) for s, c in names for p in rng.sample(prods, 12) if p != HERO]
    rows += [("Pune Plant", "India", "demo", HERO, "2312"), ("Stuttgart Plant", "Germany", "demo", HERO, "2312"), ("Turin Lab", "Italy", "demo", HERO, "2406"),
             ("Osaka Site", "Japan", "other-customer", HERO, "2312")]  # another tenant: must never show up for 'demo'
    return rows


if __name__ == "__main__":
    import sys

    from .config import ROOT
    if "--config" in sys.argv:
        write_config(ROOT)
    print(f"wrote {write_raw(ROOT / 'data/raw')} DITA files")
