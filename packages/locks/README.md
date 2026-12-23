# Edge dependency lock

`edge-windows-py311.lock` is what `/join/{code}` installs with `pip --require-hashes`.

Regenerate it with **Python 3.11 on Windows**. Another version resolves different environment markers and the install then fails closed.

```powershell
py -3.11 -m venv lockenv
lockenv\Scripts\python -m pip install --dry-run --ignore-installed --only-binary=:all: --report report.json -r edge.in
python make_lock.py report.json > edge-windows-py311.lock
```
