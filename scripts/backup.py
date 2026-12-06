import os
import sqlite3
import tarfile
import tempfile
from datetime import datetime
from pathlib import Path

from studio_voice.store import Store

ROOT = Path(__file__).resolve().parents[1]


def backup(data, output):
    source = Store(data)
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output) as temporary:
        staging = Path(temporary)
        snapshot = staging / "studio.db"
        archive = staging / "backup.tar.gz"
        with source.connect() as locked:
            # The write lock keeps audio and SQLite references consistent.
            locked.execute("BEGIN IMMEDIATE")
            with source.connect() as reader, sqlite3.connect(snapshot) as target:
                reader.backup(target)
            with tarfile.open(archive, "w:gz") as bundle:
                bundle.add(snapshot, arcname="database/studio.db")
                for (filename,) in locked.execute("SELECT DISTINCT path FROM history WHERE path IS NOT NULL"):
                    path = Path(filename).resolve()
                    relative = path.relative_to(data)
                    bundle.add(path, arcname=str(relative), recursive=False)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        destination = output / f"studio-{stamp}.tar.gz"
        archive.rename(destination)
    return destination


if __name__ == "__main__":
    directory = Path(os.environ.get("STUDIO_DATA", ROOT / "data")).resolve()
    print(backup(directory, directory / "backups"))
