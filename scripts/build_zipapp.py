"""Build the source-only, deterministic single-file CLI with the standard library."""

from hashlib import sha256
from pathlib import Path
from zipfile import ZIP_STORED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
FILES = (
    "LICENSE",
    "panread/__init__.py",
    "panread/__main__.py",
    "panread/_win32.py",
    "panread/local.py",
    "panread/auth.py",
    "panread/approval.py",
    "panread/bdpan.py",
    "panread/proxy.py",
    "panread/share.py",
    "panread/share_files.py",
    "panread/operations.py",
    "panread/write_api.py",
    "panread/client.py",
    "panread/core.py",
    "panread/extract.py",
    "panread/transport.py",
)
ENTRY = b"from panread.__main__ import main\nraise SystemExit(main())\n"


def build(output):
    output.mkdir(parents=True, exist_ok=True)
    dest = output / "panread.pyz"
    content = {"__main__.py": ENTRY}
    # Use an explicit allowlist. Never archive a developer's working tree.
    for name in FILES:
        source = ROOT / name
        if source.resolve() != source or not source.is_file():
            raise ValueError("Expected a regular source file")
        content[name] = source.read_bytes().replace(b"\r\n", b"\n")
    with ZipFile(dest, mode="w", compression=ZIP_STORED) as app:
        for name, payload in content.items():
            info = ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            app.writestr(info, payload)
    digest = sha256(dest.read_bytes()).hexdigest()
    (output / "SHA256SUMS").write_bytes(f"{digest}  {dest.name}\n".encode())
    return digest


if __name__ == "__main__":
    print(build(ROOT / "dist"))
