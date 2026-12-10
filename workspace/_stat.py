import pathlib

root = pathlib.Path(__file__).resolve().parent.parent / "backend" / "app"
rows = []
tot = 0
for p in sorted(root.rglob("*.py")):
    if "__pycache__" in p.parts or p.is_relative_to(root / "agent" / "skills"):
        continue
    n = len(p.read_text(encoding="utf-8").splitlines())
    tot += n
    rel = p.relative_to(root).as_posix()
    rows.append((n, rel))
rows.sort(reverse=True)
for n, f in rows:
    print(f"{n:6d}  {f}")
print("TOTAL_LINES", tot)
print("FILE_COUNT", len(rows))
