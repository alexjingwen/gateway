"""质量评测和规格合并共用的分组校验与本地 JSON 快照写入。"""
import json
import os
import pathlib
import tempfile


def row_group(sid):
    """可独立补测的分组。agent_text 族包含短问答和工具题两个组。"""
    if sid.startswith("agent_instr"):
        return "agent_instr"
    if sid.startswith("agent_text"):
        return "agent_short"
    if sid.startswith("ocr"):
        return "agent_ocr"
    if sid.startswith("contest"):
        return "contest"
    if sid.startswith("code"):
        return "code"
    raise ValueError("unknown task id: " + sid)


def failed_groups(rows):
    """只检查有请求的组。答案错误仍是有效样本，请求错误才剔除。"""
    attempted, answered = set(), set()
    for row in rows:
        group = row_group(row["id"])
        attempted.add(group)
        if not row.get("error"):
            answered.add(group)
    return sorted(attempted - answered)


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
