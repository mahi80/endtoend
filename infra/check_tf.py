"""Quick offline check of the Terraform files: they parse, and every reference points to something that exists.
`terraform validate` in CI is the full check; this one needs no downloads of providers."""
import re
import sys
from pathlib import Path

import hcl2


def names(t):
    return t.strip('"')


def main() -> int:
    res, data, var, loc, bad = set(), set(), set(), set(), []
    files = sorted((Path(__file__).parent / "aws").glob("*.tf"))
    text = ""
    for f in files:
        d = hcl2.loads(f.read_text())
        text += re.sub(r"#.*", "", f.read_text())
        for kind, out in (("resource", res), ("data", data)):
            for b in d.get(kind, []):
                for t, x in b.items():
                    out |= {f"{names(t)}.{names(n)}" for n in x if not n.startswith("__")}
        var |= {names(v) for b in d.get("variable", []) for v in b if not v.startswith("__")}
        loc |= {names(k) for b in d.get("locals", []) for k in b if not k.startswith("__")}
    for r in sorted(set(re.findall(r"(?<![\w.])(?:data\.)?(?:aws|random|archive)_\w+\.\w+", text))):
        pool = data if r.startswith("data.") else res
        if r.removeprefix("data.") not in pool:
            bad.append(r)
    bad += [f"var.{v}" for v in sorted(set(re.findall(r"\bvar\.(\w+)", text)) - var)]
    bad += [f"local.{v}" for v in sorted(set(re.findall(r"\blocal\.(\w+)", text)) - loc)]
    print(f"{len(files)} files, {len(res)} resources" + (f", unknown references: {bad}" if bad else ", all references resolve"))
    return bool(bad)


if __name__ == "__main__":
    sys.exit(main())
