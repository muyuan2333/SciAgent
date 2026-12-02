"""平台侧路径围栏：工作空间绑定根目录后，越界读写一律拒绝。

放在 `plugins/` 而不是 `apps/api/`：插件运行时是独立包，不能反向 import apps.api，
而围栏的强制点就在 `PluginRuntime.invoke`。

为什么平台自己要校验
--------------------
MCP 文件系统插件的「允许目录」只是**那个 server 的约定**。用户随时可以再接一个
能写别处的插件、换一个 OpenAPI 工具、或者干脆换掉 server 参数——只靠插件参数
约束不了「agent 只能在这个文件夹里工作」。

所以真正的保证放在统一入口：所有插件调用都过 `PluginRuntime.invoke`，
在那里把参数里出现的本地路径逐个 `realpath` 后与工作空间根目录比对。
这一层挡得住，才谈得上「确保」；挡不住就是配置约定，别写成能力。

判定规则
--------
- 根目录为空 → 不限制（默认空间即如此，行为与升级前一致）；
- 只检查**看起来像本地路径**的字符串：`http://`、`https://`、`file://`、`s3://`
  这类带 scheme 的一律跳过（那是出网，归出网白名单管，不归这里）；
- 相对路径按根目录解析，`..` 逃逸会被 `realpath` 折叠后暴露出来；
- Windows 下大小写不敏感（`normcase`）。
"""
from __future__ import annotations

import os
import re
from typing import Any, Iterable

#: 常见的路径型参数名（MCP filesystem / 通用工具都用这些）
PATH_KEYS: tuple[str, ...] = (
    "path", "paths", "file", "files", "file_path", "filepath", "filename",
    "dir", "dirs", "directory", "folder", "root", "cwd", "workdir",
    "target", "targets", "source", "src", "dst", "dest", "destination",
    "input", "input_path", "output", "output_path", "out_path", "save_to",
)

_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://")


def normalize_root(root: Any) -> str:
    """归一化根目录；返回空串表示不限制。

    只做 `expanduser` + `realpath`，**不检查存在性**——检查放在建空间时做，
    这里若因为目录被删就拒绝一切调用，会把用户的运行整条卡死。
    """
    raw = str(root or "").strip()
    if not raw:
        return ""
    return os.path.realpath(os.path.expanduser(raw))


def looks_like_path(value: Any) -> bool:
    """是不是「本地路径」。带 scheme 的 URL 不算，纯文本/数字也不算。"""
    if not isinstance(value, str):
        return False
    s = value.strip()
    if not s or len(s) > 4000:
        return False
    if _SCHEME.match(s):
        return False
    if os.path.isabs(s) or s.startswith("~") or s.startswith("."):
        return True
    return ("/" in s) or ("\\" in s)


def resolve(root: str, raw: str) -> str:
    """把参数里的路径解析成绝对真实路径（相对路径按根目录展开）。"""
    p = os.path.expanduser(str(raw).strip())
    if not os.path.isabs(p):
        p = os.path.join(root, p)
    return os.path.realpath(p)


def is_inside(root: str, candidate: str) -> bool:
    """candidate 是否在 root 之内（含 root 本身）。"""
    if not root:
        return True
    r = os.path.normcase(os.path.realpath(root))
    c = os.path.normcase(os.path.realpath(candidate))
    try:
        return os.path.commonpath([r, c]) == r
    except ValueError:            # 不同盘符：commonpath 会抛，直接判越界
        return False


def iter_paths(params: Any, key: str = "", depth: int = 0) -> Iterable[tuple[str, str]]:
    """递归找出参数里所有疑似本地路径，产出 `(参数名, 值)`。"""
    if isinstance(params, dict):
        for k, v in params.items():
            name = str(k)
            if name.lower() in PATH_KEYS:
                for item in (v if isinstance(v, (list, tuple)) else [v]):
                    if looks_like_path(item):
                        yield name, str(item).strip()
            else:
                if isinstance(v, str) and os.path.isabs(v):
                    yield name, v.strip()
                yield from iter_paths(v, name, depth + 1)
    elif isinstance(params, (list, tuple)):
        for v in params:
            if isinstance(v, str):
                if (key.lower() in PATH_KEYS and looks_like_path(v)) or os.path.isabs(v):
                    yield key, v.strip()
            else:
                yield from iter_paths(v, key, depth + 1)


def guard(root: Any, params: Any) -> dict[str, Any]:
    """检查一次调用的所有路径参数。

    返回 `{"ok": True}` 或
    `{"ok": False, "key", "value", "root", "reason"}`——**不抛异常**，
    由调用方转成结构化错误并留痕。
    """
    norm = normalize_root(root)
    if not norm:
        return {"ok": True}
    for key, value in iter_paths(params):
        resolved = resolve(norm, value)
        if not is_inside(norm, resolved):
            return {"ok": False, "key": key, "value": value,
                    "root": norm, "resolved": resolved,
                    "reason": f"路径越界：{key}={value} 不在工作空间根目录 {norm} 内"}
    return {"ok": True}


__all__ = ["PATH_KEYS", "normalize_root", "looks_like_path", "resolve",
           "is_inside", "iter_paths", "guard"]
