"""Prepare the pinned Dify 1.13.3 Weaviate adapter for an offline image build.

Read the upstream module on stdin and write the replacement to stdout. No Dify
connection or live installation is involved. The helper is embedded verbatim so
the deployed deletion logic and the locally tested logic stay identical.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import inspect
import sys
import textwrap

UPSTREAM_SHA256 = "b11f856238a4d24a0b70a95881078eaea5440503c6f226f7bf6317340bba1d8d"


def delete_nodes(collection, ids: list[str], filters) -> None:
    """Resolve Dify node IDs to the current objects, guarding against replacement."""
    if not isinstance(ids, list) or any(not isinstance(key, str) or not key.strip() for key in ids):
        raise ValueError("Invalid Dify node ID list")
    keys = list(dict.fromkeys(ids))

    def combine(conditions):
        return conditions[0] if len(conditions) == 1 else filters.any_of(conditions)

    def node_filter(key):
        return filters.by_property("doc_id").equal(key)

    # Finish validation across the entire request before issuing any writes.
    # Later transport failures can still require an idempotent retry.
    resolved = {}
    for offset in range(0, len(keys), 32):
        batch = keys[offset : offset + 32]
        result = collection.query.fetch_objects(
            filters=combine([node_filter(key) for key in batch]),
            limit=len(batch) + 1,
            return_properties=["doc_id"],
        )
        for row in result.objects:
            key = row.properties.get("doc_id")
            if key not in batch or key in resolved or not row.uuid:
                raise RuntimeError("Ambiguous Weaviate node mapping")
            resolved[key] = row.uuid
    if len(set(resolved.values())) != len(resolved):
        raise RuntimeError("Ambiguous Weaviate object mapping")

    found = list(resolved)
    for offset in range(0, len(found), 32):
        batch = found[offset : offset + 32]
        query = combine([node_filter(key) for key in batch])
        guards = [filters.by_id().equal(resolved[key]) & node_filter(key) for key in batch]
        # A new document with the same text can reuse the same object UUID.
        # A physical ID alone is never sufficient authority to remove the row.
        reply = collection.data.delete_many(where=combine(guards))
        if reply.failed or reply.successful != len(guards) or reply.matches != len(guards):
            raise RuntimeError("Weaviate deletion count mismatch")
        if collection.query.fetch_objects(
            filters=query, limit=1, return_properties=["doc_id"]
        ).objects:
            raise RuntimeError("Weaviate nodes still present")


def object_key(doc) -> str:
    """Key retries by the logical chunk, even when multiple chunks share text."""
    node = (doc.metadata or {}).get("doc_id")
    if isinstance(node, str) and node.strip():
        return "dify-node:" + node
    return doc.page_content


def resolve_write_ids(collection, documents, proposed, filters):
    """Reuse a verified legacy physical key on replay, without merging distinct nodes."""
    from uuid import NAMESPACE_URL, uuid5

    if len(documents) != len(proposed) or len(set(proposed)) != len(proposed):
        raise ValueError("Invalid or duplicate write keys")
    resolved = list(proposed)
    for offset in range(0, len(documents), 32):
        batch = documents[offset : offset + 32]
        by_node = {}
        plain = set()
        conditions = []
        for i, doc in enumerate(batch, offset):
            meta = doc.metadata or {}
            node = meta.get("doc_id")
            if node is None and not meta.get("document_id"):
                plain.add(proposed[i])
                conditions.append(filters.by_id().equal(proposed[i]))
                continue
            if not isinstance(node, str) or not node.strip():
                raise ValueError("Missing Dify node identity")
            by_node[node] = i
            conditions.extend(
                [
                    filters.by_property("doc_id").equal(node),
                    filters.by_id().equal(proposed[i]),
                ]
            )
        rows = collection.query.fetch_objects(
            filters=filters.any_of(conditions),
            limit=len(batch) + 1,
            return_properties=["doc_id", "document_id"],
        ).objects
        seen = set()
        for row in rows:
            props = row.properties
            node = props.get("doc_id")
            if str(row.uuid) in plain and node is None and not props.get("document_id"):
                continue
            if node not in by_node or node in seen or not row.uuid:
                raise ValueError("Ambiguous existing vector identity")
            i = by_node[node]
            doc = documents[i]
            if str(props.get("document_id") or "") != str(doc.metadata.get("document_id") or ""):
                raise ValueError("Existing node belongs to a different document")
            uid = str(row.uuid)
            legacy = str(uuid5(NAMESPACE_URL, doc.page_content))
            if uid not in (legacy, proposed[i]) or (uid != proposed[i] and uid in proposed):
                raise ValueError("Unrecognized vector key or legacy content change")
            resolved[i] = uid
            seen.add(node)
    if len(set(resolved)) != len(resolved):
        raise ValueError("Duplicate physical vector keys")
    return resolved


def literal_candidates(rows, query, allowed_ids, top_k, scan):
    """Recover a short Chinese substring lost at word boundaries, within existing filters."""
    import re

    if (
        not isinstance(allowed_ids, (list, tuple, set, frozenset))
        or not allowed_ids
        or not all(isinstance(i, str) and i.strip() for i in allowed_ids)
        or type(top_k) is not int
        or not 1 <= top_k <= 10
        or not isinstance(query, str)
        or not re.fullmatch(r"[\u4e00-\u9fff]{5,64}", query)
    ):
        return rows
    if any(query in (item.properties.get("text") or "") for item in rows):
        return rows
    permitted = set(allowed_ids)
    exact = []
    seen = set()
    # A failed supplemental lookup must not discard a successful BM25 search.
    try:
        for item in scan("*" + query + "*", top_k):
            props = item.properties
            node = props.get("doc_id")
            if not isinstance(node, str) or not node.strip() or node in seen:
                continue
            if props.get("document_id") not in permitted:
                continue
            text = props.get("text")
            if not isinstance(text, str) or query not in text:
                continue
            exact.append(item)
            seen.add(node)
    except Exception:
        return rows
    if not exact:
        return rows
    rest = [item for item in rows if item.properties.get("doc_id") not in seen]
    return (exact + rest)[:top_k]


def prepare_adapter(
    source: bytes, *, lookup_only: bool = False, identity_only: bool = False
) -> bytes:
    """Patch node identity, deletion and scoped full-text lookup in the audited upstream adapter."""
    if lookup_only and identity_only:
        raise ValueError("Select one adapter mode")
    if hashlib.sha256(source).hexdigest() != UPSTREAM_SHA256:
        raise ValueError("Unexpected Dify Weaviate adapter digest")
    if lookup_only:
        return _patch_lookup(source)
    tree = ast.parse(source)
    (method,) = (
        member
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "WeaviateVector"
        for member in node.body
        if isinstance(member, ast.FunctionDef) and member.name == "delete_by_ids"
    )
    lines = source.splitlines(keepends=True)
    helper = textwrap.indent(inspect.getsource(delete_nodes), "        ")
    body = (
        '        """Delete objects by Dify logical node IDs."""\n'
        "        if not ids or not self._client.collections.exists(self._collection_name):\n"
        "            return\n\n"
        + helper
        + "\n        delete_nodes(self._client.collections.use(self._collection_name), ids, Filter)\n"
    )
    updated = (
        b"".join(lines[: method.lineno]) + body.encode() + b"".join(lines[method.end_lineno :])
    )
    # The upstream UUID5(content) collides across distinct Dify nodes.
    original = b"            uuid_val = _uuid.uuid5(URL_NAMESPACE, doc.page_content)"
    if updated.count(original) != 1:
        raise ValueError("Unexpected Weaviate UUID generator")
    updated = updated.replace(
        b"        uuids = []\n        for doc in documents:",
        textwrap.indent(inspect.getsource(object_key), "        ").encode()
        + b"\n        uuids = []\n        for doc in documents:",
        1,
    ).replace(original, b"            uuid_val = _uuid.uuid5(URL_NAMESPACE, object_key(doc))")
    if b"        def object_key(" not in updated:
        raise ValueError("Missing Weaviate node key helper")
    anchor = b"        objs: list[DataObject] = []"
    tail = b"        return ids_out"
    if updated.count(anchor) != 1 or updated.count(tail) != 1:
        raise ValueError("Unexpected Weaviate batch method")
    guard = textwrap.indent(inspect.getsource(resolve_write_ids), "        ").encode()
    updated = updated.replace(
        anchor,
        guard + b"\n        uuids = resolve_write_ids(col, documents, uuids, Filter)\n" + anchor,
    ).replace(
        tail,
        b'        if col.batch.failed_objects:\n            raise RuntimeError("Weaviate batch write failed")\n'
        + tail,
    )
    compile(updated, "weaviate_vector.py", "exec")
    return updated if identity_only else _patch_lookup(updated)


def _patch_lookup(updated: bytes) -> bytes:
    """Keep the production adapter's original identity and deletion policies intact."""
    start = updated.index(b"    def search_by_full_text(")
    loop = updated.index(b"        for obj in res.objects:", start)
    supplement = textwrap.indent(inspect.getsource(literal_candidates), "        ").encode()
    supplement += b"""
        def scan_literal(pattern, limit):
            if where is None:
                return []
            return col.query.fetch_objects(
                filters=where & Filter.by_property(Field.TEXT_KEY.value).like(pattern),
                limit=limit, return_properties=props, include_vector=True,
            ).objects

        for obj in literal_candidates(res.objects, query, doc_ids, top_k, scan_literal):"""
    updated = (
        updated[:loop] + supplement + updated[loop + len(b"        for obj in res.objects:") :]
    )
    compile(updated, "weaviate_vector.py", "exec")
    return updated


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--lookup-only",
        action="store_true",
        help="Only patch full-text lookup. Preserve node IDs and deletion behavior.",
    )
    parser.add_argument(
        "--identity-only",
        action="store_true",
        help="Patch logical writes and deletions while retaining upstream search.",
    )
    args = parser.parse_args()
    sys.stdout.buffer.write(
        prepare_adapter(
            sys.stdin.buffer.read(), lookup_only=args.lookup_only, identity_only=args.identity_only
        )
    )
