import argparse
import os
import shutil
import sqlite3
import tarfile
import tempfile
from pathlib import Path, PurePosixPath

AUDIO_DIRS = {"recordings", "synthesized"}
DATABASE = PurePosixPath("database/studio.db")


def restore(archive, destination):
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"恢复目录已存在：{destination}")
    with tempfile.TemporaryDirectory(dir=destination.parent) as workspace:
        staging = Path(workspace) / "data"
        staging.mkdir()
        files = set()
        with tarfile.open(archive, "r:gz") as bundle:
            for member in bundle:
                relative = PurePosixPath(member.name)
                if (not member.isfile() or relative.is_absolute() or ".." in relative.parts
                        or relative in files or not relative.parts
                        or (relative != DATABASE and relative.parts[0] not in AUDIO_DIRS)):
                    raise ValueError(f"不支持的备份条目：{member.name}")
                target = staging / relative
                target.parent.mkdir(parents=True, exist_ok=True)
                with bundle.extractfile(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                files.add(relative)
        if DATABASE not in files:
            raise ValueError("备份缺少 SQLite 数据库")
        db = sqlite3.connect(staging / DATABASE)
        try:
            with db:
                if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("SQLite 完整性校验失败")
                rows = db.execute("SELECT id, kind, path FROM history WHERE path IS NOT NULL").fetchall()
                for record, kind, filename in rows:
                    folder = "recordings" if kind == "asr" else "synthesized"
                    suffix = PurePosixPath(filename).parts[-4:]
                    relative = PurePosixPath(folder, *suffix)
                    if relative not in files:
                        raise ValueError(f"备份缺少记录 {record} 的音频")
                    db.execute("UPDATE history SET path=? WHERE id=?", (str(destination / relative), record))
                db.execute("DELETE FROM sessions")
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='pending_file_deletions'").fetchone():
                    db.execute("DELETE FROM pending_file_deletions")
        finally:
            db.close()
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"恢复目录已存在：{destination}")
        staging.rename(destination)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("archive", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    restore(args.archive, args.destination.absolute())
    print(args.destination.absolute())


if __name__ == "__main__":
    main()
