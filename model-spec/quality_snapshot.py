"""质量评测和规格合并共用的本地 JSON 快照写入。"""
import json
import os
import pathlib
import tempfile


def revision(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns


def save_snapshot(path, payload, expected):
    """先在同一目录写完，检测到长时间跑分期间文件已改变就停止替换。"""
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent,
                                         prefix="." + path.name + ".", delete=False) as f:
            tmp = pathlib.Path(f.name)
            json.dump(payload, f, ensure_ascii=False, indent=2, allow_nan=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        if revision(path) != expected:
            raise RuntimeError(f"{path.name} 在运行期间已变更，已取消写入")
        if expected is not None:
            tmp.chmod(path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
