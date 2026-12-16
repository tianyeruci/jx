"""Plan a single missing Dify vector mapping from a fully verified collection.

No I/O. The caller supplies the complete active child manifest and vector
snapshot, and must compare them again before applying any returned plan.
"""

from math import isfinite
from uuid import NAMESPACE_URL, uuid5


def plan_repair(dataset, expected, stored, dimensions):
    """Return an insert-only plan for a unique same-content sibling or None."""
    if not dataset or not expected or type(dimensions) is not int or dimensions < 1:
        raise ValueError("Missing dataset or vector contract")
    rows = {}
    for document, node, digest, text in expected:
        if node in rows or not all(
            isinstance(x, str) and x.strip() for x in (document, node, digest, text)
        ):
            raise ValueError("Ambiguous logical node")
        rows[node] = (document, digest, text)

    physical = set()
    sources = {}
    seen = {}
    for item in stored:
        key = item["doc_id"]
        uid = item["uuid"]
        doc = item["document_id"]
        body = item["text"]
        if (
            item["dataset_id"] != dataset
            or key in seen
            or uid in physical
            or rows.get(key) != (doc, item["doc_hash"], body)
        ):
            raise ValueError("Inconsistent or orphaned node")
        if uid not in (
            str(uuid5(NAMESPACE_URL, body)),
            str(uuid5(NAMESPACE_URL, "dify-node:" + key)),
        ):
            raise ValueError("Unrecognized physical identity")
        source = item["source"]
        if (
            not isinstance(source, str)
            or not source.strip()
            or sources.setdefault(doc, source) != source
        ):
            raise ValueError("Unknown or conflicting document source")
        v = item["vector"]
        if (
            not isinstance(v, list)
            or len(v) != dimensions
            or not any(v)
            or not all(type(n) in (int, float) and isfinite(n) for n in v)
        ):
            raise ValueError("Invalid embedding")
        seen[key] = item
        physical.add(uid)
    missing = rows.keys() - seen.keys()
    if not missing:
        return None
    if len(missing) != 1:
        raise ValueError("Expected one unmapped logical child")
    key = next(iter(missing))
    doc, h, t = rows[key]
    twins = [q for q in seen.values() if q["doc_hash"] == h and q["text"] == t]
    if len(twins) != 1 or twins[0]["document_id"] == doc or doc not in sources:
        raise ValueError("No unambiguous twin and independent provenance")
    uid = str(uuid5(NAMESPACE_URL, "dify-node:" + key))
    if uid in physical:
        raise ValueError("Occupied target key")
    return dict(
        uuid=uid,
        dataset_id=dataset,
        document_id=doc,
        doc_id=key,
        doc_hash=h,
        text=t,
        source=sources[doc],
        vector=list(twins[0]["vector"]),
    )
