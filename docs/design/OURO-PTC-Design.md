### 3.2 Phase 0 fixture

```python
listing = call("Glob", {"path": "docs/specs", "pattern": "*.md"})
if listing["is_error"]:
    return {"value": {"status": "listing_failed", "hits": []}}

names = listing["structured"]["matches"][:5]
hits, failed, incomplete = [], [], []
for name in names:
    page = call("Read", {"path": "docs/specs/" + name, "limit": 30})
    if page["is_error"]:
        failed.append(name)
        continue
    if "approval" in page["content"].lower():
        hits.append(name)
    next_line = page["structured"]["next_offset"]
    if (page["output_truncated"] or page["structured"]["line_truncated"]
            or (next_line is not None and next_line <= 30)):
        incomplete.append(name)

return {"value": {"checked": len(names) - len(failed), "hits": hits,
                  "failed": failed, "incomplete": incomplete}}
```
