"""PDFs and scans only: Textract -> a DITA topic and map, so they go through the same silver and gold steps.

Key layout: raw/<product>/pdf/<release>/<name>.pdf
"""
from __future__ import annotations

import re
import time
from xml.sax.saxutils import escape, quoteattr

from ..aws import client


def blocks_to_dita(blocks: list[dict], topic_id: str, title: str) -> str:
    by = {b["Id"]: b for b in blocks}

    def kids(b, kind):
        return [by[i] for r in b.get("Relationships", []) if r["Type"] == "CHILD" for i in r["Ids"] if i in by and by[i]["BlockType"] == kind]

    in_table = {w["Id"] for t in blocks if t["BlockType"] == "TABLE" for c in kids(t, "CELL") for w in kids(c, "WORD")}
    out = []
    for b in blocks:
        if b["BlockType"] == "LINE" and not {w["Id"] for w in kids(b, "WORD")} & in_table:
            out.append(f"<p>{escape(b['Text'])}</p>")
        elif b["BlockType"] == "TABLE":
            grid: dict[int, dict[int, str]] = {}
            for c in kids(b, "CELL"):
                grid.setdefault(c["RowIndex"], {})[c["ColumnIndex"]] = " ".join(w["Text"] for w in kids(c, "WORD"))
            rows = "".join(f"<strow>{''.join(f'<stentry>{escape(r[i])}</stentry>' for i in sorted(r))}</strow>" for _, r in sorted(grid.items()))
            out.append(f"<section><simpletable>{rows}</simpletable></section>")
    return f'<?xml version="1.0" encoding="UTF-8"?>\n<reference id={quoteattr(topic_id)}><title>{escape(title)}</title><refbody>{"".join(out)}</refbody></reference>\n'


def pdf_to_dita(bucket: str, key: str, prefix: str = "raw/", poll: float = 3, timeout: float = 600) -> list[str]:
    m = re.fullmatch(rf"{re.escape(prefix)}([a-z0-9-]+)/pdf/(\d{{4}})/([^/]+)\.pdf", key, re.I)
    if not m:
        raise ValueError(f"PDF is not under <product>/pdf/<release>/: {key}")
    product, release, name = m[1], m[2], re.sub(r"[^a-z0-9]+", "_", m[3].lower())
    tx = client("textract")
    job = tx.start_document_analysis(DocumentLocation={"S3Object": {"Bucket": bucket, "Name": key}}, FeatureTypes=["TABLES", "LAYOUT"])["JobId"]
    blocks, token, end = [], None, time.monotonic() + timeout
    while True:
        r = tx.get_document_analysis(JobId=job, **({"NextToken": token} if token else {}))
        if r["JobStatus"] == "FAILED":
            raise RuntimeError(f"Textract failed for {key}: {r.get('StatusMessage')}")
        if r["JobStatus"] == "IN_PROGRESS":
            if time.monotonic() > end:
                raise TimeoutError(key)
            time.sleep(poll)
            continue
        blocks += r["Blocks"]
        if not (token := r.get("NextToken")):
            break
    title = m[3].replace("_", " ").replace("-", " ").strip()
    the_map = (f'<?xml version="1.0" encoding="UTF-8"?>\n<map><title>{escape(title)}</title><topicmeta><othermeta name="release" content="{release}"/></topicmeta>'
               f'<topicref href="pdf_{name}.dita"/></map>\n')
    files = {f"{prefix}{product}/pdf_{name}.dita": blocks_to_dita(blocks, f"pdf_{name}", title), f"{prefix}{product}/pdf_{name}_{release}.ditamap": the_map}
    for k, body in files.items():
        client("s3").put_object(Bucket=bucket, Key=k, Body=body.encode())
    return list(files)
