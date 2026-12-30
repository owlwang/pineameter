#!/usr/bin/env python3
"""Safety-checked installer for tv_ratings (modeled on official tools/board.py).

- `check-package` runs offline on Mac without any device.
- Remote actions are never run without an interactive terminal and explicit confirmation,
  and always read the target device via vendor/pineacam-devkit/.maixpy (DEVKIT_ROOT).
- Hardware-connected paths are scheduled for B1/B3 verification on the physical board.
"""

from __future__ import annotations

import argparse
import base64
import getpass
import json
import os
from pathlib import Path
import shlex
import struct
import subprocess
import sys
import warnings

ROOT = Path(__file__).resolve().parents[1]
DEVKIT_ROOT = Path(os.environ.get("PINEACAM_DEVKIT_ROOT", str(ROOT / "vendor" / "pineacam-devkit")))
APP_ID = "tv_ratings"
PKG_FILES = frozenset({"main.py", "app.yaml", "icon.png"})


class PackageError(ValueError):
    pass


def check_package(package_dir: str | Path, app_id: str = APP_ID) -> dict:
    pdir = Path(package_dir)
    if not pdir.is_dir():
        raise PackageError(f"包目录不存在: {pdir}")
    entries = list(pdir.iterdir())
    names = {p.name for p in entries}
    if names != PKG_FILES:
        raise PackageError(f"必须恰好包含 main.py/app.yaml/icon.png 三个文件，实际: {sorted(names)}")
    for p in entries:
        if p.is_symlink() or not p.is_file():
            raise PackageError(f"不接受符号链接或特殊文件: {p.name}")
        if p.stat().st_size == 0:
            raise PackageError(f"文件为空: {p.name}")

    main_bytes = (pdir / "main.py").read_bytes()
    try:
        compile(main_bytes.decode("utf-8"), "main.py", "exec")
    except (SyntaxError, UnicodeDecodeError) as exc:
        raise PackageError(f"main.py 语法错误: {exc}") from None

    yaml_bytes = (pdir / "app.yaml").read_bytes()
    try:
        lines = yaml_bytes.decode("utf-8").splitlines()
    except UnicodeDecodeError:
        raise PackageError("app.yaml 不是 UTF-8 文本") from None
    if not lines or lines[0] != f"id: {app_id}":
        raise PackageError(f"app.yaml 首行必须是 id: {app_id}")
    id_lines = [ln for ln in lines if ln.strip().startswith("id:")]
    if len(id_lines) != 1 or "icon: icon.png" not in lines:
        raise PackageError("app.yaml 的 id 行数量或 icon 字段不符合规范")

    png = (pdir / "icon.png").read_bytes()
    if len(png) < 24 or not png.startswith(b"\x89PNG\r\n\x1a\n"):
        raise PackageError("icon.png 不是有效 PNG 文件")
    w, h = struct.unpack(">II", png[16:24])
    if w == 0 or h == 0:
        raise PackageError("icon.png 宽高为 0")

    return {
        "app_id": app_id,
        "files": sorted(PKG_FILES),
        "main_bytes": len(main_bytes),
        "icon_size": [w, h],
        "package_dir": str(pdir.resolve()),
    }


def _package_payload(package_dir: Path, app_id: str) -> bytes:
    check_package(package_dir, app_id=app_id)
    out = {
        name: base64.b64encode((package_dir / name).read_bytes()).decode("ascii")
        for name in sorted(PKG_FILES)
    }
    return json.dumps(out).encode("utf-8")


def _load_maixpy_helper():
    sys.path.insert(0, str(DEVKIT_ROOT / "skills" / "maixpy" / "scripts"))
    try:
        from maixpy_skill.config import get_device, ConfigError  # type: ignore
        from maixpy_skill.ssh import ssh_command, command_env  # type: ignore
    except ImportError as exc:
        raise SystemExit(f"找不到开发包内 MaixPy helper，请检查 {DEVKIT_ROOT}: {exc}") from None
    dev = get_device(cwd=DEVKIT_ROOT)
    if dev.device_class != "maixcam2" or dev.user != "root":
        raise SystemExit("目标设备必须配置为 maixcam2 且用户 root")
    return dev, ssh_command, command_env, ConfigError


def _remote_call(script: str, data: bytes = b"") -> None:
    dev, ssh_command, command_env, _ = _load_maixpy_helper()
    pre = f"""
import json, sys, os, pathlib, platform
from pathlib import Path
apps=Path('/maixapp/apps')
runtime=Path('/maixapp/modelbest')
refresh=apps/'gen_app_info.py'
app=apps/{APP_ID!r}
run=Path('/run/{APP_ID}')
token=run/'key'
def check(ok, msg):
    if not ok:
        raise SystemExit(msg)
check(platform.machine()=='aarch64' and runtime.is_dir() and apps.is_dir() and os.geteuid()==0,
      '目标不是预期的 PineaCAM，或未用 root 登录。未执行操作。')
"""
    args = ssh_command(dev, "python3 -c " + shlex.quote(pre + script))
    args = ["StrictHostKeyChecking=yes" if a == "StrictHostKeyChecking=accept-new" else a for a in args]
    result = subprocess.run(args, input=data, env=command_env(dev), timeout=90)
    if result.returncode:
        sys.exit("远端未完成，请查看上方提示。")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="tv_ratings 安全安装与密钥工具")
    parser.add_argument("action", choices=["check-package", "status", "set-key", "clear-key", "install", "archive"])
    parser.add_argument("--package-dir", default=str(ROOT / "dist" / "board_app"))
    parser.add_argument("--app-id", default=APP_ID)
    args = parser.parse_args(argv)

    pdir = Path(args.package_dir)
    if args.action == "check-package":
        try:
            info = check_package(pdir, app_id=args.app_id)
        except PackageError as exc:
            print(f"CHECK FAILED: {exc}", file=sys.stderr)
            return 1
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return 0

    # Remote actions below: interactive terminal confirmation required
    status_script = """
print('目标确认: aarch64 PineaCAM 环境')
print('刷新脚本', '可用' if refresh.is_file() else '缺失')
print('应用目录', '已存在' if app.exists() or app.is_symlink() else '可新建')
print('busy 标记', '占用中' if (runtime/'run/busy').exists() else '空闲')
print('临时 Key', '已设置(未读取)' if token.is_file() else '未设置')
"""
    if args.action == "status":
        _remote_call(status_script)
        return 0

    if not sys.stdin.isatty():
        raise SystemExit("请在本人交互式终端运行，不要经管道或聊天转发。")

    if args.action == "set-key":
        print(f"目标 Key 将写入 /run/{args.app_id}/key（本次开机临时有效，0600）")
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            secret = getpass.getpass("输入 MAP 个人 Key（不回显，直接回车取消） ").strip()
        if not secret:
            raise SystemExit("已取消")
        _remote_call(
            """
check(not run.is_symlink(), '密钥目录异常')
run.mkdir(mode=0o700, exist_ok=True)
st = run.stat()
check(run.is_dir() and st.st_uid == 0 and not (st.st_mode & 0o077), '密钥目录权限异常')
secret = sys.stdin.buffer.read(4097).strip()
check(0 < len(secret) <= 4096 and all(33 <= c <= 126 for c in secret), 'Key 为空或含非法字符')
try:
    fd = os.open(str(token), os.O_CREAT|os.O_WRONLY|os.O_EXCL|os.O_NOFOLLOW, 0o600)
except FileExistsError:
    raise SystemExit('已有临时 Key，未覆盖；如需更换请先执行 clear-key')
with os.fdopen(fd, 'wb') as f:
    f.write(secret)
print('临时 Key 已写入（0600）')
""",
            secret.encode("ascii", errors="strict"),
        )
        return 0

    confirm = input(f"目标为 tv_ratings 的 {args.action} 操作，核对后输入 yes 继续: ").strip()
    if confirm != "yes":
        raise SystemExit("已取消")

    if args.action == "clear-key":
        _remote_call(
            """
check(not run.is_symlink() and not token.is_symlink(), '密钥路径异常')
if token.is_file():
    token.unlink()
print('临时 Key 已清除')
"""
        )
    elif args.action == "install":
        _remote_call(
            """
import base64, subprocess, tempfile
check(refresh.is_file(), '缺少首页刷新脚本')
check(not app.exists() and not app.is_symlink(), '同名目录已存在，未覆盖')
check(not (runtime/'run/busy').exists(), '设备忙，请先退出其他应用')
data = json.load(sys.stdin)
names = {'main.py', 'app.yaml', 'icon.png'}
check(set(data) == names, '文件清单不符')
files = {k: base64.b64decode(v, validate=True) for k, v in data.items()}
check(files['app.yaml'].splitlines()[0] == b'id: """ + APP_ID + """', 'app.yaml id 不匹配')
compile(files['main.py'], 'main.py', 'exec')
def rebuild():
    return subprocess.run([sys.executable, str(refresh)], cwd=apps, capture_output=True, timeout=30).returncode == 0
app.mkdir(mode=0o755)
try:
    for name, chunk in files.items():
        with (app/name).open('xb') as f:
            f.write(chunk)
        check((app/name).read_bytes() == chunk, '写入校验失败')
    check(rebuild(), '首页刷新失败，回滚')
except BaseException:
    for name in names:
        p = app/name
        if p.is_file() and p.read_bytes() == files[name]:
            p.unlink()
    app.rmdir()
    try:
        rebuild()
    except Exception:
        pass
    raise
print('已安装 tv_ratings 并刷新首页。执行 mode exit 后请从首页图标启动验证。')
""",
            _package_payload(pdir, args.app_id),
        )
    elif args.action == "archive":
        _remote_call(
            """
import subprocess, time
check(refresh.is_file() and app.is_dir() and not app.is_symlink(), '应用目录不存在或异常')
check(not (runtime/'run/busy').exists(), '设备忙')
check((app/'app.yaml').read_bytes().splitlines()[0] == b'id: """ + APP_ID + """', '应用 id 不符')
check(not (app/'.modelbest_shell').exists(), '拒绝移动预装应用')
local = json.load(sys.stdin)
for name in ('app.yaml', 'icon.png', 'main.py'):
    check((app/name).is_file() and not (app/name).is_symlink(), '文件类型异常')
    check((app/name).read_bytes() == base64.b64decode(local[name]), '板上文件与本地包不一致，先核对')
target = Path('/maixapp') / ('tv_ratings_backup_' + str(time.time_ns()))
check(not target.exists(), '备份路径冲突')
app.rename(target)
r = subprocess.run([sys.executable, str(refresh)], cwd=apps, capture_output=True, timeout=30)
if r.returncode != 0:
    target.rename(app)
    raise SystemExit('刷新失败，已回滚')
print('已移出首页并保留备份:', target)
""",
            _package_payload(pdir, args.app_id),
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
