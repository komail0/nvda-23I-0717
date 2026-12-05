"""Append/refresh one snapshot entry in evidence/data_manifest.json.

    python scripts/data_manifest.py v1 data/nvda.csv
canonical_sha256 follows the contract: bars sorted by date, json.dumps(sort_keys,
compact separators, allow_nan=False); prices parsed as float, volume as int.
"""
import csv, hashlib, json, pathlib, re, subprocess, sys

version, path = sys.argv[1], pathlib.Path(sys.argv[2])
raw = path.read_bytes()
with path.open(newline="") as f:
    bars = [{"date": r["date"], **{k: float(r[k]) for k in ("open", "high", "low", "close")},
             "volume": int(r["volume"])} for r in csv.DictReader(f)]
bars.sort(key=lambda b: b["date"])
canon = json.dumps(bars, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
dvc_file = path.with_name(path.name + ".dvc").read_text()
entry = {
    "version": version,
    "path": str(path),
    "rows": len(bars),
    "first_date": bars[0]["date"],
    "last_date": bars[-1]["date"],
    "dvc_md5": re.search(r"md5: (\w+)", dvc_file).group(1),
    "file_sha256": hashlib.sha256(raw).hexdigest(),
    "canonical_sha256": hashlib.sha256(canon.encode("utf-8")).hexdigest(),
    "git_commit_of_dvc_file": "see git tag data-" + version,
    "source": "all_stocks_5yr.csv filtered Name==NVDA (scripts/extract_nvda.py)",
}
out = pathlib.Path("evidence/data_manifest.json")
doc = json.loads(out.read_text()) if out.exists() else {"snapshots": []}
doc["snapshots"] = [s for s in doc["snapshots"] if s["version"] != version] + [entry]
out.write_text(json.dumps(doc, indent=2) + "\n")
print(json.dumps(entry, indent=2))
