"""CloudStorageLink: immutable OSS objects, small Git references. Python 3.11+."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
import hashlib
import json
import os
from pathlib import Path, PureWindowsPath
import re
import stat
import subprocess
import sys
import tempfile
from urllib.parse import quote, unquote, urlsplit
import uuid

FORMAT = "cloud-storage-link/v1"
CHUNK = 1024 * 1024


class Error(Exception):
    """Safe, user-facing error; never wrap raw SDK messages/credentials."""


def require(condition, message):
    if not condition:
        raise Error(message)


def safe_path(value):
    """Reject reparse points before resolving, including missing target ancestors."""
    raw = Path(value).expanduser()
    require(".." not in raw.parts, "不接受含 .. 的路径")
    require(not str(raw).startswith(("\\\\.\\", "\\\\?\\")), "不接受设备路径")
    require(not any(PureWindowsPath(p).is_reserved() for p in raw.parts if p != raw.anchor),
            "不接受 Windows 保留文件名")
    path = Path(os.path.abspath(raw))
    for item in (path, *path.parents):
        if item == Path(item.anchor):
            continue
        require(not any(ord(c) < 32 for c in item.name), "路径包含控制字符")
        require(not any(c in item.name for c in ':<>|"'), "路径包含特殊设备/数据流字符")
        require(not item.name.endswith((" ", ".")), "不接受尾随空格或点的文件名")
        require(not PureWindowsPath(item.name).is_reserved(), "不接受 Windows 保留文件名")
        if os.path.lexists(item):
            info = item.lstat()
            require(not stat.S_ISLNK(info.st_mode)
                    and not getattr(info, "st_file_attributes", 0) & 0x400,
                    "不接受符号链接或目录联接")
    return path


def read_bytes(path):
    path = safe_path(path)
    if not path.exists():
        return None
    require(path.is_file(), "目标不是普通文件")
    return path.read_bytes()


def parse_json(data):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, "JSON 包含重复字段")
            result[key] = value
        return result
    try:
        result = json.loads(data, object_pairs_hook=pairs)
    except (ValueError, UnicodeError, TypeError) as exc:
        raise Error("无效 JSON") from exc
    require(isinstance(result, dict), "JSON 顶层必须是对象")
    return result


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


@dataclass(frozen=True)
class Config:
    endpoint: str
    region: str
    bucket: str
    prefix: str = ""
    namespace: str = ""
    access: str = "private"

    @property
    def base(self):
        return "/".join(p for p in (self.prefix, self.namespace) if p) + "/"

    def url(self, key, version=None):
        url = f"https://{self.bucket}.oss-{self.region}.aliyuncs.com/{quote(key, safe='/')}"
        return url + "?versionId=" + quote(version, safe="") if version else url

    @classmethod
    def load(cls, path):
        data = read_bytes(path)
        require(data is not None and len(data) <= 65536, "配置缺失或过大")
        value = parse_json(data)
        require({"endpoint", "region", "bucket", "namespace"} <= set(value)
                <= {"endpoint", "region", "bucket", "prefix", "namespace", "access"},
                "配置需要 endpoint/region/bucket/namespace，可选 access/prefix")
        require(all(isinstance(v, str) and (v or k == "prefix") for k, v in value.items()),
                "配置字段必须是字符串；只有 prefix 可以为空")
        cfg = cls(**value)
        require(cfg.access in ("public", "private"), "access 必须是 public 或 private")
        require(re.fullmatch(r"[a-z0-9-]+", cfg.region), "无效 region")
        # Fail closed: arbitrary endpoints must never receive credentials from a reference.
        require(cfg.endpoint == f"https://oss-{cfg.region}.aliyuncs.com", "首版仅支持地域对应的官方公网 HTTPS Endpoint")
        require(re.fullmatch(r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]", cfg.bucket), "无效 Bucket")
        require(not cfg.prefix or all(re.fullmatch(r"[a-zA-Z0-9_-]+", part)
                    for part in cfg.prefix.split("/")), "prefix 只能包含普通英文路径段")
        require(re.fullmatch(r"[a-zA-Z0-9_-]+", cfg.namespace), "无效 namespace")
        return cfg


def validate_ref(data, cfg):
    ref = parse_json(data)
    require(set(ref) <= {"format", "uri", "url", "access", "size", "sha256", "version_id"}, "引用包含未知字段")
    require(ref.get("format") == FORMAT, "不是支持的 CloudStorageLink 引用")
    require(ref.get("access", "private") == cfg.access, "引用的 public/private 类型与配置不匹配")
    require(type(ref.get("size")) is int and ref["size"] >= 0, "无效 size")
    require(isinstance(ref.get("sha256"), str) and re.fullmatch(r"[0-9a-f]{64}", ref["sha256"]), "无效 SHA-256")
    require(isinstance(ref.get("uri"), str), "引用缺少 URI")
    try:
        uri = urlsplit(ref["uri"])
        key = unquote(uri.path[1:], errors="strict")
    except (ValueError, UnicodeError) as exc:
        raise Error("无效 OSS URI") from exc
    require(uri.scheme == "oss" and uri.netloc == cfg.bucket and not uri.query and not uri.fragment,
            "引用不在配置允许的 Bucket 内，或含查询参数")
    require(uri.path.startswith("/") and key.startswith(cfg.base), "引用不在配置允许的 namespace 内")
    require(all(p not in ("", ".", "..") for p in key.split("/"))
            and "\\" not in key and not any(ord(c) < 32 for c in key), "无效对象路径")
    require(ref["uri"] == f"oss://{cfg.bucket}/{quote(key, safe='/')}", "URI 必须采用规范百分号编码")
    if "version_id" in ref:
        require(isinstance(ref["version_id"], str) and 0 < len(ref["version_id"]) < 4096
                and not any(ord(c) < 32 for c in ref["version_id"]), "无效 version_id")
    if "url" in ref:
        require(ref["url"] == cfg.url(key, ref.get("version_id")), "URL 必须是对应对象的固定链接，不能包含签名或其他地址")
    return ref, key


def git(root, *args, input=None):
    env = os.environ.copy()
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        env.pop(name, None)
    env["GIT_TERMINAL_PROMPT"] = "0"
    result = subprocess.run(["git", "--no-optional-locks", "-C", str(root), *args],
                            input=input, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    require(result.returncode in (0, 1), "Git 检查失败，请确认工作树和 Git 安装")
    return result


@dataclass
class Workspace:
    root: Path
    path: Path
    state_dir: Path

    @classmethod
    def find(cls, value):
        path = safe_path(value)
        parent = path if path.is_dir() else path.parent
        require(parent.is_dir(), "父目录不存在")
        result = git(parent, "rev-parse", "--show-toplevel")
        require(result.returncode == 0, "文件必须位于 Git 工作树内")
        root = safe_path(result.stdout.decode("utf-8").strip())
        require(path.is_relative_to(root), "文件位于工作树之外")
        rel = path.relative_to(root)
        require(not any(p.lower() in (".git", ".local", ".local-config", ".ssh", ".aws", ".aliyun")
                        or p.lower() == ".env" or p.lower().startswith(".env.") for p in rel.parts),
                "拒绝操作 Git 内部文件或常见凭据路径")
        require(path.name not in (".gitignore", ".gitattributes"), "不能外置 Git 控制文件")
        directory = git(root, "rev-parse", "--path-format=absolute", "--git-path", "cloud-storage-link")
        return cls(root, path, safe_path(directory.stdout.decode("utf-8").strip()))

    def relative(self, path):
        return path.relative_to(self.root).as_posix()

    def tracked(self, path):
        return bool(git(self.root, "ls-files", "-z", "--", ":(literal)" + self.relative(path)).stdout)

    def ignored(self, path):
        return git(self.root, "check-ignore", "--no-index", "-z", "--stdin",
                   input=self.relative(path).encode("utf-8") + b"\0").returncode == 0


def ignore_rule(relative):
    return "/" + "".join("\\" + c if c in "\\*?[]!# " else c for c in relative)


@contextmanager
def locked_file(path, mode="read"):
    """Windows denies concurrent writes/deletes; POSIX uses advisory flock."""
    path = safe_path(path)
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        import msvcrt
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        create = kernel.CreateFileW
        create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        create.restype = wintypes.HANDLE
        handle = create(str(path), 0x80000000 if mode == "read" else 0xC0000000,
                        1 if mode == "read" else 0, None, 3 if mode == "read" else 4, 0x80, None)
        require(handle != ctypes.c_void_p(-1).value, "文件正被写入/占用，或无读取权限")
        flags = os.O_RDONLY if mode == "read" else os.O_RDWR
        fd = msvcrt.open_osfhandle(handle, flags | os.O_BINARY)
        stream = os.fdopen(fd, "rb" if mode == "read" else "r+b")
    else:
        import fcntl
        stream = open(path, "rb" if mode == "read" else "a+b")
        try:
            fcntl.flock(stream, (fcntl.LOCK_SH if mode == "read" else fcntl.LOCK_EX) | fcntl.LOCK_NB)
        except OSError:
            stream.close()
            raise Error("文件正被其他操作占用")
    try:
        yield stream
    finally:
        stream.close()


@contextmanager
def workspace_lock(ws):
    safe_path(ws.state_dir).mkdir(parents=True, exist_ok=True)
    with locked_file(ws.state_dir / "operation.lock", "write"):
        yield


def atomic_write(path, data, expected=None):
    """Optimistic content check + atomic replace; cooperating callers hold repo lock."""
    path = safe_path(path)
    require(read_bytes(path) == expected, "文件被并发修改，停止写入")
    fd, name = tempfile.mkstemp(prefix=".csl-", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        require(read_bytes(path) == expected, "文件被并发修改，停止写入")
        if expected is None:
            os.link(temporary, path)  # Atomic no-clobber, including Windows/NTFS.
        else:
            os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def append_rule(path, rule, expected):
    """Append only, under OS lock. Never truncate the user's ignore file."""
    safe_path(path.parent).mkdir(parents=True, exist_ok=True)
    require(read_bytes(path) == expected, "忽略文件被并发修改")
    with locked_file(path, "write") as stream:
        stream.seek(0)
        current = stream.read()
        require(current == (expected or b""), "忽略文件被并发修改")
        line = rule.encode("utf-8")
        if line in current.splitlines():
            return
        suffix = (b"\n" if current and not current.endswith(b"\n") else b"") + line + b"\n"
        stream.seek(0, os.SEEK_END)
        stream.write(suffix)
        stream.flush()
        os.fsync(stream.fileno())


def fingerprint(path, crc_factory=None):
    digest = hashlib.sha256()
    crc = crc_factory() if crc_factory else None
    size = 0
    with open(safe_path(path), "rb") as stream:
        before = os.fstat(stream.fileno())
        while chunk := stream.read(CHUNK):
            size += len(chunk)
            digest.update(chunk)
            if crc:
                crc.update(chunk)
        after = os.fstat(stream.fileno())
    require((before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
            and size == after.st_size, "计算校验值时源文件发生变化")
    result = {"size": size, "sha256": digest.hexdigest()}
    if crc:
        result["crc64"] = str(crc.sum64())
    return result


def matches(ref, fp):
    return ref["size"] == fp["size"] and ref["sha256"] == fp["sha256"]


class OSS:
    """Thin official SDK adapter. Constructed only with explicit network permission."""

    def __init__(self, cfg):
        try:
            import alibabacloud_oss_v2 as sdk
        except ImportError as exc:
            raise Error("请先安装 requirements.txt 中的 OSS SDK") from exc
        prefix = "OSS_" + cfg.access.upper()
        aid, secret = os.getenv(prefix + "_ACCESS_KEY_ID"), os.getenv(prefix + "_ACCESS_KEY_SECRET")
        require(aid and secret, f"缺少 {prefix}_ACCESS_KEY_ID / {prefix}_ACCESS_KEY_SECRET")
        self.sdk, self.cfg = sdk, cfg
        self.client = sdk.Client(sdk.Config(
            region=cfg.region, endpoint=cfg.endpoint, signature_version="v4",
            credentials_provider=sdk.credentials.StaticCredentialsProvider(aid, secret, os.getenv(prefix + "_SESSION_TOKEN")),
            retry_max_attempts=3, connect_timeout=10, readwrite_timeout=60,
            enabled_redirect=False, disable_upload_crc64_check=False, disable_download_crc64_check=False))

    @staticmethod
    def crc_factory():
        from alibabacloud_oss_v2.crc import Crc64
        return Crc64(0)

    def head(self, key, version=None):
        try:
            result = self.client.head_object(self.sdk.HeadObjectRequest(
                bucket=self.cfg.bucket, key=key, version_id=version))
        except (self.sdk.exceptions.ServiceError, self.sdk.exceptions.OperationError) as exc:
            detail = exc
            for _ in range(5):
                if not isinstance(detail, self.sdk.exceptions.OperationError):
                    break
                detail = detail.unwrap()
            if (isinstance(detail, self.sdk.exceptions.ServiceError) and detail.status_code == 404
                    and detail.code in ("NoSuchKey", "NoSuchVersion", "NotFound")):
                return None
            raise
        return {"size": result.content_length, "crc64": result.hash_crc64,
                "version_id": result.version_id, "storage_class": result.storage_class,
                "restore": result.restore}

    def upload(self, path, key, checkpoint):
        state = self.client.get_bucket_versioning(self.sdk.GetBucketVersioningRequest(bucket=self.cfg.bucket))
        result = self.client.uploader(parallel_num=2, part_size=8 * CHUNK,
                                      enable_checkpoint=True, leave_parts_on_error=True,
                                      # SDK 1.4.1 uses dirname(basedir); retain separator.
                                      checkpoint_dir=str(checkpoint) + os.sep).upload_file(
            self.sdk.PutObjectRequest(bucket=self.cfg.bucket, key=key,
                                      acl="default" if self.cfg.access == "public" else "private",
                                      forbid_overwrite=True, storage_class="Standard"), str(path))
        if state.version_status in ("Enabled", "Suspended"):
            require(result.version_id, "版本控制 Bucket 未返回版本 ID，停止发布引用")
        return result.version_id

    def download(self, key, version, path):
        self.client.get_object_to_file(self.sdk.GetObjectRequest(
            bucket=self.cfg.bucket, key=key, version_id=version), str(path))

    def url(self, key, version, expires):
        return self.client.presign(self.sdk.GetObjectRequest(
            bucket=self.cfg.bucket, key=key, version_id=version), expires=timedelta(seconds=expires)).url


def remote_for(args, cfg, factory):
    require(args.allow_network, "云端操作需显式添加 --allow-network；本地预览使用 put --dry-run")
    return factory(cfg)


def verify_remote(meta, fp):
    require(meta is not None, "云端对象不存在")
    require(meta["size"] == fp["size"] and meta.get("crc64") is not None
            and str(meta["crc64"]) == fp["crc64"], "远端大小或 CRC64 不一致，停止登记")


def put(args, cfg, ws, factory):
    source = ws.path
    require(source.is_file(), "源文件不存在或不是普通文件")
    require(source != safe_path(args.config), "不能上传当前配置文件")
    require(not ws.tracked(source), "源文件已被 Git/LFS 跟踪；请单独审批迁移")
    refpath = safe_path(str(source) + ".txt")
    old_ref = read_bytes(refpath)
    previous = validate_ref(old_ref, cfg)[0] if old_ref is not None else None
    require(not ws.ignored(refpath), "引用被现有 Git 忽略规则排除，请先处理")
    ignore = ws.root / ".gitignore"
    old_ignore = read_bytes(ignore)
    rule = ignore_rule(ws.relative(source))
    with locked_file(source):
        fp = fingerprint(source)
        if previous and not matches(previous, fp):
            require(args.update_ref, "素材变化；更新引用需显式 --update-ref")
        if args.dry_run:
            return {"status": "dry-run", "source": str(source), "reference": str(refpath),
                    "key_pattern": cfg.base + "<upload-id>/" + source.name, "access": cfg.access,
                    "ignore_rule": rule, **fp}
        require(args.allow_network, "云端操作需显式添加 --allow-network；本地预览使用 put --dry-run")
        with workspace_lock(ws):
            require(read_bytes(refpath) == old_ref and read_bytes(ignore) == old_ignore, "预检后文件被并发修改")
            remote = remote_for(args, cfg, factory)
            fp = fingerprint(source, remote.crc_factory)
            identity = hashlib.sha256(json_bytes([str(source), cfg.endpoint, cfg.bucket, cfg.base, fp])).hexdigest()
            statepath = ws.state_dir / (identity + ".json")
            saved = read_bytes(statepath)
            if previous and matches(previous, fp):
                ref = previous.copy()
            elif saved:
                ref = validate_ref(saved, cfg)[0]
                require(matches(ref, fp), "上传记录不匹配")
            else:
                key = cfg.base + uuid.uuid4().hex + "/" + source.name
                ref = {"format": FORMAT, "access": cfg.access, "uri": f"oss://{cfg.bucket}/{quote(key, safe='/')}",
                       "size": fp["size"], "sha256": fp["sha256"]}
                atomic_write(statepath, json_bytes(ref))
                saved = json_bytes(ref)
            _, key = validate_ref(json_bytes(ref), cfg)
            try:
                meta = remote.head(key, ref.get("version_id"))
                if meta is None:
                    require(not (previous and matches(previous, fp)), "已有引用的远端对象缺失；不自动重建或覆盖")
                    version = remote.upload(source, key, ws.state_dir)
                    if version:
                        ref["version_id"] = version
                    atomic_write(statepath, json_bytes(ref), saved)
                    saved = json_bytes(ref)
                    meta = remote.head(key, ref.get("version_id"))
                verify_remote(meta, fp)
                if meta.get("version_id"):
                    ref["version_id"] = meta["version_id"]
                ref["access"] = cfg.access
                ref["url"] = cfg.url(key, ref.get("version_id"))
                require(matches(ref, fingerprint(source)), "上传期间源文件变化，不发布引用")
                # Persist recovery even when the subsequent local registration fails.
                current_state = read_bytes(statepath)
                atomic_write(statepath, json_bytes(ref), current_state)
                require(read_bytes(refpath) == old_ref, "引用被并发修改")
                require(read_bytes(ignore) == old_ignore, "忽略文件被并发修改")
                new_ref = json_bytes(ref)
                if old_ref != new_ref:
                    atomic_write(refpath, new_ref, old_ref)
                if not ws.ignored(source):
                    append_rule(ignore, rule, old_ignore)
                require(ws.ignored(source) and not ws.ignored(refpath), "登记未完成：请检查 Git 忽略规则")
            except Exception as exc:
                raise Error("上传/登记未完成；源文件保留，远端可能已完成。修复后重复命令可恢复；记录位于 Git 内部 cloud-storage-link 目录。原因："
                            + safe_error(exc)) from exc
            return {"status": "ok", "reference": str(refpath), **ref}


def load_reference(ws, cfg):
    require(ws.path.name.endswith(".txt"), "引用必须以 .txt 结尾")
    data = read_bytes(ws.path)
    require(data is not None and len(data) <= 65536, "引用缺失或过大")
    ref, key = validate_ref(data, cfg)
    target = safe_path(str(ws.path)[:-4])
    target_ws = Workspace.find(target)
    require(target_ws.root == ws.root, "目标不在同一工作树内")
    return ref, key, target


def recovery_plan(ws, cfg):
    """Shared, read-only preflight for get and restore."""
    ref, key, target = load_reference(ws, cfg)
    require(not ws.tracked(target), "目标已被 Git 跟踪，不写入")
    require(ws.ignored(target) and not ws.ignored(ws.path), "先恢复正确的 Git 忽略规则，再下载")
    if target.exists():
        require(matches(ref, fingerprint(target)), "目标已存在且内容不同，不覆盖")
        return ref, key, target, "skipped"
    return ref, key, target, "download"


def get(args, cfg, ws, factory):
    original_reference = read_bytes(ws.path)
    ref, key, target, action = recovery_plan(ws, cfg)
    if action == "skipped":
        return {"status": "skipped", "target": str(target), "verified": "sha256"}
    remote = remote_for(args, cfg, factory)
    with workspace_lock(ws):
        meta = remote.head(key, ref.get("version_id"))
        require(meta is not None and meta["size"] == ref["size"], "远端对象缺失或大小不符")
        if meta.get("storage_class") not in (None, "Standard", "IA"):
            require('ongoing-request="false"' in (meta.get("restore") or ""), "归档对象尚未解冻；工具不会触发收费取回")
        temporary = safe_path(target.parent / (".csl-" + uuid.uuid4().hex + ".part"))
        exclude_result = git(ws.root, "rev-parse", "--path-format=absolute", "--git-path", "info/exclude")
        exclude = safe_path(exclude_result.stdout.decode("utf-8").strip())
        append_rule(exclude, ignore_rule(ws.relative(temporary)), read_bytes(exclude))
        require(ws.ignored(temporary), "暂存文件未被 Git 排除")
        try:
            # Reserve exactly this name before passing it to the SDK.
            with temporary.open("xb"):
                pass
            remote.download(key, ref.get("version_id"), temporary)
            require(matches(ref, fingerprint(temporary)), "下载校验失败，不发布目标文件")
            require(read_bytes(ws.path) == original_reference, "下载期间引用变化，不发布目标文件")
            safe_path(target)
            os.link(temporary, target)  # Atomic no-clobber; never os.replace here.
        finally:
            temporary.unlink(missing_ok=True)
    return {"status": "ok", "target": str(target), "verified": "sha256"}


def restore(args, cfg, ws, factory):
    """Sequential bulk get; Git enumerates files without traversing ignored trees."""
    require(ws.path.is_dir(), "restore 范围必须是仓库根目录或子目录")
    listed = git(ws.root, "ls-files", "--cached", "--others", "--exclude-standard", "-z",
                 "--", ":(literal)" + ws.relative(ws.path))
    require(listed.returncode == 0, "无法列出恢复范围")
    items, jobs = [], []
    for name in sorted(set(listed.stdout.decode("utf-8").split("\0"))):
        if not name.endswith(".txt"):
            continue
        path = ws.root / name
        if not path.is_relative_to(ws.path):
            continue
        item = {"reference": name}
        try:
            child = Workspace.find(path)  # Reject links and credential paths before reading.
            if child.root != ws.root or not path.exists():
                continue  # Separate repositories and locally deleted files are out of scope.
            require(path.is_file(), "引用路径不是普通文件")
            with path.open("rb") as stream:
                data = stream.read(65537)
            # Only explicit CSL format markers are candidates, never arbitrary *.txt.
            try:
                value = parse_json(data)
                marker = value.get("format")
                candidate = isinstance(marker, str) and marker.startswith("cloud-storage-link/")
            except Error:
                candidate = bool(re.search(rb'"format"\s*:\s*"cloud-storage-link/', data))
            if not candidate:
                continue
            require(len(data) <= 65536, "引用超过 64 KiB")
            ref, _, target, action = recovery_plan(child, cfg)
            require(read_bytes(path) == data, "预览期间引用变化")
            item.update(status=action, target=ws.relative(target), size=ref["size"])
            if action == "download":
                jobs.append((child, data, item))
        except Exception as exc:
            item.update(status="failed", error=safe_error(exc))
        items.append(item)

    estimated_bytes = sum(item["size"] for _, _, item in jobs)
    remote = None

    def shared_remote(config):
        nonlocal remote
        if remote is None:
            remote = factory(config)
        return remote

    interrupted = False
    if not args.dry_run and jobs:
        require(args.allow_network, "批量下载需 --allow-network；先用 restore --dry-run 预览")
        for child, data, item in jobs:
            try:
                require(read_bytes(child.path) == data, "预览后引用变化，跳过本次恢复")
                outcome = get(args, cfg, child, shared_remote)
                item["status"] = "downloaded" if outcome["status"] == "ok" else "skipped"
            except KeyboardInterrupt:
                item.update(status="failed", error="操作已中断")
                interrupted = True
                break
            except Exception as exc:
                item.update(status="failed", error=safe_error(exc))
    counts = {state: sum(item["status"] == state for item in items)
              for state in ("download", "downloaded", "skipped", "failed")}
    return {"status": "failed" if counts["failed"] else ("dry-run" if args.dry_run else "ok"),
            "scope": str(ws.path), "dry_run": args.dry_run, "interrupted": interrupted,
            "summary": {"references": len(items), "pending": counts["download"],
                        "downloaded": counts["downloaded"], "skipped": counts["skipped"],
                        "failed": counts["failed"], "estimated_download_bytes": estimated_bytes,
                        "downloaded_bytes": sum(item["size"] for item in items if item["status"] == "downloaded")},
            "items": items}


def check(args, cfg, ws, factory):
    ref, key, target = load_reference(ws, cfg)
    local = "missing" if not target.exists() else ("matches" if matches(ref, fingerprint(target)) else "mismatch")
    ignored = ws.ignored(target) and not ws.tracked(target) and not ws.ignored(ws.path)
    result = {"status": "ok", "local": local, "git_ignore_ok": ignored, "remote": "not-checked"}
    if not args.local:
        meta = remote_for(args, cfg, factory).head(key, ref.get("version_id"))
        result["remote"] = "missing" if meta is None else ("size-matches" if meta["size"] == ref["size"] else "size-mismatch")
    if local == "mismatch" or not ignored or result["remote"] in ("missing", "size-mismatch"):
        result["status"] = "failed"
    result["remote_content_verified"] = False
    return result


def safe_error(exc):
    if isinstance(exc, Error):
        return str(exc)
    # SDK error strings can contain Authorization/URLs; inspect only whitelisted fields.
    current = exc
    for _ in range(5):
        code = getattr(current, "code", None)
        status = getattr(current, "status_code", None)
        if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", code):
            return f"OSS {status if isinstance(status, int) else ''} {code}"
        unwrap = getattr(current, "unwrap", None)
        if not callable(unwrap):
            break
        current = unwrap()
    return type(exc).__name__ + "（原始异常已隐藏以避免泄露凭据）"


def parser():
    p = argparse.ArgumentParser(description="文件存 OSS，引用进 Git；默认禁止联网。")
    p.add_argument("--config", required=True, help="受信任的本地 JSON 配置")
    p.add_argument("--allow-network", action="store_true", help="显式允许本次云端请求/生成临时签名链接")
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("put", "get", "restore", "check", "url"):
        cmd = sub.add_parser(name)
        cmd.add_argument("path")
        if name == "restore":
            cmd.add_argument("--dry-run", action="store_true", help="离线预览目录内的引用和预计下载量")
        if name == "put":
            cmd.add_argument("--dry-run", action="store_true")
            cmd.add_argument("--update-ref", action="store_true")
        if name == "check":
            cmd.add_argument("--local", action="store_true", help="只做本地检查，不需要 SDK/凭据")
        if name == "url":
            cmd.add_argument("--signed", action="store_true", help="显式生成临时签名链接；默认输出无凭据的固定链接")
            cmd.add_argument("--expires", type=int, default=3600)
    return p


def main(argv=None, factory=OSS):
    args = parser().parse_args(argv)
    try:
        cfg = Config.load(args.config)
        ws = Workspace.find(args.path)
        if args.command == "url":
            require(1 <= args.expires <= 604800, "有效期必须在 1..604800 秒内")
            ref, key, _ = load_reference(ws, cfg)
            if args.signed:
                result = {"url": remote_for(args, cfg, factory).url(key, ref.get("version_id"), args.expires),
                          "requested_expires_seconds": args.expires}
            else:
                result = {"url": cfg.url(key, ref.get("version_id")), "access": cfg.access}
        else:
            result = {"put": put, "get": get, "restore": restore, "check": check}[args.command](args, cfg, ws, factory)
        print(json.dumps(result, ensure_ascii=False))
        return 1 if result.get("status") == "failed" else 0
    except (Exception, KeyboardInterrupt) as exc:
        print(json.dumps({"status": "error", "error": safe_error(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1


if __name__ == "__main__":
    for output in (sys.stdout, sys.stderr):
        if hasattr(output, "reconfigure"):
            output.reconfigure(encoding="utf-8")
    raise SystemExit(main())
