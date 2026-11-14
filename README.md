# CloudStorageLink

文件存云端，引用进 Git。

面向项目大文件与个人资产的轻量工具包：操作文档 + 命令行工具，不强制采用 Agent Skill 格式。

## 当前能力

一个 Python CLI，五个命令：

| 命令 | 作用 |
|---|---|
| `put 文件 --dry-run` | 只读本地预览，不联网、不写文件、不需要 SDK 或凭据 |
| `put 文件` | 上传 → 大小/CRC64 校验 → 同名引用 → 精确 Git 忽略规则 |
| `get 引用.txt` | 下载 → SHA-256 校验 → 恢复原路径，绝不覆盖不同内容 |
| `restore 目录 --dry-run` | 离线预览整个仓库或子目录中的引用、恢复状态与预计下载量 |
| `restore 目录` | 批量恢复缺失资产；相同内容跳过，冲突/失败逐项报告并继续 |
| `check 引用.txt --local` | 本地引用、文件和 Git 忽略检查，不联网 |
| `check 引用.txt` | 另加远端 HEAD 存在性/大小检查，不冒充完整内容校验 |
| `url 引用.txt` | 离线输出固定 HTTPS 链接，不需要 Key；私有链接仍需鉴权 |
| `url 引用.txt --signed` | 按需生成临时签名链接，不写回引用、不验证对象可达性 |

需要云端请求或生成临时签名链接时，必须显式传入全局参数 `--allow-network`。工具不会创建 Bucket、修改 Bucket 权限、删除源文件/云对象、自动提交或推送。

状态：已完成本地测试、真实 SDK 离线分片续传测试，以及两个 Bucket 的小文件上传、下载、克隆后 restore 和匿名访问验证。多 GiB 实传、真实网络中断续传和费用表现尚未验证。

## 安装与本地测试

要求 Python 3.11+、Git；本次在 Windows / Python 3.12 测试。恢复文件使用同目录硬链接实现原子“不覆盖”，Windows 目标盘建议 NTFS；不支持硬链接的文件系统会安全失败，不退化为覆盖操作。

```powershell
cd E:\1-Projects\CloudStorageLink
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

测试在临时目录创建 Git 仓库、测试文件和本地提交，不修改真实项目、不访问 OSS；测试套件阻断网络连接。无需真实配置或凭据。

测试覆盖：public/private 凭据隔离与上传 ACL、固定链接与显式签名、旧引用兼容、20 MiB 文件的真实 SDK 分片中断续传、临时 Git 克隆后批量恢复、范围隔离、离线预览无副作用、失败继续/再次补齐和下载并发冲突。真实符号链接测试在系统权限不足时跳过，重解析点拒绝逻辑另有模拟测试覆盖。

本地验证（2026-11-14，Python 3.12.2）：63 项测试，62 项通过，1 项真实符号链接测试因系统权限跳过；编译检查及 `pip check` 通过。离线测试不使用真实 Key。

### OSS 实测记录（2026-11-14）

经授权，使用各自 RAM 用户在北京地域的两个 Bucket 各上传一个无敏感内容的小文件，路径为 `CloudStorageLink/<随机UUID>/smoke-test.txt`：

| Bucket | 上传、下载、克隆后 restore | 匿名 GET |
|---|---|---|
| `p-cloudspace-pub` | 通过，103 字节，内容一致 | 200，内容一致 |
| `p-cloudspace` | 通过，104 字节，内容一致 | 403 `AccessDenied` |

`restore --dry-run` 正确列出缺失文件；重复恢复跳过相同内容；恢复后的原文件仍被 Git 忽略，克隆工作树干净。实测修正了 SDK 将 `NoSuchKey` 包装为 `OperationError` 时的识别，并增加离线回归测试。未修改 Bucket/RAM 权限，未删除或覆盖现有云对象；两个测试对象保留。此结果只证明本次对象和操作，不代表所有配置的完整安全审计。

## 配置

私有配置参考 `config.example.json`，公开配置参考 `config.public.example.json`。将配置保存到已被忽略的 `.local-config/project-a.private.json` 或 `.local-config/project-a.public.json`：

```json
{
  "endpoint": "https://oss-cn-beijing.aliyuncs.com",
  "region": "cn-beijing",
  "bucket": "p-cloudspace",
  "access": "private",
  "namespace": "project-a"
}
```

公开配置将 `bucket` 改为 `p-cloudspace-pub`、`access` 改为 `public`。`cn-beijing` 仅是地域示例，必须按 Bucket 实际地域同时调整 region 和 endpoint。首版只支持对应地域的官方公网 HTTPS Endpoint，不接受自定义域名或内网 Endpoint。

`namespace` 填项目名，使用英文、数字、下划线或连字符，直接作为 Bucket 一级目录；个人资产仓库也同样处理。默认没有 `cloud-storage-link/` 外层目录。可选 `prefix` 仅用于兼容旧目录，省略或空字符串均表示无外层目录。未填 `access` 的旧配置按 private 处理。

### 两个用户、两组 Key

通过受信任的当前进程环境注入对应用户的凭据：

| access | Bucket / RAM 用户 | 必需环境变量 |
|---|---|---|
| private | `p-cloudspace` / `cloudstorage-private` | `OSS_PRIVATE_ACCESS_KEY_ID`、`OSS_PRIVATE_ACCESS_KEY_SECRET` |
| public | `p-cloudspace-pub` / `cloudstorage-public` | `OSS_PUBLIC_ACCESS_KEY_ID`、`OSS_PUBLIC_ACCESS_KEY_SECRET` |

STS 临时凭据还需同组 `OSS_PRIVATE_SESSION_TOKEN` 或 `OSS_PUBLIC_SESSION_TOKEN`；长期 AccessKey 不需要 Session Token。缺少所选组的 Key 直接失败，不回退另一组或旧的 `OSS_ACCESS_KEY_ID` / `OSS_ACCESS_KEY_SECRET`。持有对应用户 Key 的任意主机均可读写其 Bucket，不按主机区分权限。

Key 文件可留在 `.local-config/`；该目录被 Git 忽略，并被工具拒绝作为资产处理。**工具不自动扫描 Key 文件、不自动加载 `.env`**，需由可信的本地启动流程将所选 Key 注入上述环境变量。不要把密钥值写进命令历史、引用、日志或聊天。不从引用读取 Endpoint 或凭据，不输出 SDK 原始异常。

### 权限与链接

- `p-cloudspace`：Bucket ACL 为 private、阻止公共访问开启；上传对象显式设置 `private`。
- `p-cloudspace-pub`：Bucket ACL 为 public-read、阻止公共访问关闭（账号级也不能阻止）；上传对象设置 `default`，继承 Bucket 公共读权限，不开放匿名写入。
- 两个 RAM 用户分别仅获对应 Bucket 权限：Bucket 资源上的 `oss:GetBucketVersioning`，对象资源 `bucket/*` 上的 `oss:PutObject`、`oss:GetObject`、`oss:GetObjectVersion`、`oss:ListParts`。不需删除、修改 Bucket ACL 或列举整个 Bucket 的权限；工具不自行调整 RAM 策略。
- public 上传成功返回固定 HTTPS URL，可公开访问；private 同样返回固定 HTTPS URL，但不含签名，匿名访问应被 OSS 拒绝。工具不把 Key 拼入 URL；私有资产用 `get` / `restore` 鉴权获取。
- 私有资产需临时在浏览器查看时，使用 `url --signed`。签名链接有效期内，拿到链接的人无需另持 Key 即可访问；不要提交到 Git 或写入公开日志。实际有效期也受临时凭据到期限制。
- public 的匿名可读性、private 的匿名拒绝依赖实际云端权限；本地测试不能证明这些权限已经生效。OSS 默认域名可能强制下载，博客内嵌展示应另行配置自定义域名；当前 CLI 不管理域名。

## 使用

先离线预览。此命令可直接使用示例配置检查一个 Git 工作树内未跟踪的文件：

```powershell
.\.venv\Scripts\python.exe cloud_storage_link.py --config config.example.json put "E:\Projects\ProjectA\assets\demo.mp4" --dry-run
```

实际配置与权限确认、授权云端操作之后：

```powershell
# 上传并登记；不会自动提交
.\.venv\Scripts\python.exe cloud_storage_link.py --config .local-config/project-a.private.json --allow-network put "E:\Projects\ProjectA\assets\demo.mp4"

# 仅明确更换素材时，允许更新本地引用；旧云对象保留
.\.venv\Scripts\python.exe cloud_storage_link.py --config .local-config/project-a.private.json --allow-network put "E:\Projects\ProjectA\assets\demo.mp4" --update-ref

# 本地检查
.\.venv\Scripts\python.exe cloud_storage_link.py --config .local-config/project-a.private.json check "E:\Projects\ProjectA\assets\demo.mp4.txt" --local

# 在新克隆中恢复所需文件
.\.venv\Scripts\python.exe cloud_storage_link.py --config .local-config/project-a.private.json --allow-network get "E:\Projects\ProjectA\assets\demo.mp4.txt"

# 离线查看固定链接；不会使私有对象公开
.\.venv\Scripts\python.exe cloud_storage_link.py --config .local-config/project-a.private.json url "E:\Projects\ProjectA\assets\demo.mp4.txt"

# 显式获取临时链接；输出包含访问凭据，不要写入公开日志
.\.venv\Scripts\python.exe cloud_storage_link.py --config .local-config/project-a.private.json --allow-network url "E:\Projects\ProjectA\assets\demo.mp4.txt" --signed --expires 3600
```

公开资产换用 `.local-config/project-a.public.json`，其余命令相同。public 也可直接用浏览器下载；CLI `get` / `restore` 仍使用 public 用户 Key，以保持相同的版本定位、检查和恢复流程。

成功输出 JSON，退出码 0；失败输出脱敏 JSON 到 stderr，退出码 1。`check` 发现不一致也返回 1。参数用法错误由 argparse 返回 2。

### 克隆后批量恢复

先克隆仓库（包含引用文件和 `.gitignore`），安装本工具并准备匹配该项目的配置；需要下载时注入对应 private/public 用户的 Key。以下在工具工程目录执行，目录路径为示例：

```powershell
# 整个仓库的离线预览：无凭据、无 SDK 也能运行，不下载、不改文件
.\.venv\Scripts\python.exe cloud_storage_link.py --config .local-config/project-a.private.json restore "E:\Projects\ProjectA" --dry-run

# 一键恢复整个仓库；仍需要显式授权云端访问
.\.venv\Scripts\python.exe cloud_storage_link.py --config .local-config/project-a.private.json --allow-network restore "E:\Projects\ProjectA"

# 仅恢复某个子目录（递归），不处理仓库其他目录
.\.venv\Scripts\python.exe cloud_storage_link.py --config .local-config/project-a.private.json --allow-network restore "E:\Projects\ProjectA\assets"
```

- 范围必须是现有 Git 工作树根目录或子目录；`restore .` 表示当前目录。不会递归进入子模块或另一个嵌套仓库，需要对它们单独执行。
- 使用 Git 列出的已跟踪和未被忽略的未跟踪文件，只识别含 `cloud-storage-link/` 格式标识的 `.txt`。普通文本不处理；忽略目录中的未跟踪文件、已在本地删除的引用不处理。不自动从 Git 历史还原引用。
- 格式损坏但仍可识别标识、未知格式版本、配置不匹配、非法路径等逐项报告；不静默改用其他账号或扩大 Bucket/namespace 范围。每次命令只使用一份配置；混用 public/private 的仓库建议按子目录分开恢复，否则不匹配项报告失败。
- 本地内容与引用的大小及 SHA-256 一致则跳过，缺失则下载；已有不同内容、被 Git 跟踪、或缺少正确忽略规则都报告失败，不覆盖、不自动修改规则。恢复后的源文件仍被 Git 忽略。
- `--dry-run` 校验本地已有文件，因此大文件校验可能花时间；不查询远端，不能保证对象存在或权限可用。预计下载量只累计可恢复的缺失文件，不是精确账单或磁盘空间保证。
- 顺序下载，单项失败继续处理其他项；再次运行会跳过已经校验一致的文件，只补缺失项。全都已存在且一致时，不需要 `--allow-network` 或凭据。
- 最后在 stdout 输出一份 JSON：`items` 列出每项结果，`summary` 含引用数、待下载数、成功数、跳过数、失败数、预计下载字节数和本次成功下载字节数。发生逐项失败时仍输出此汇总，退出码为 1；全部成功或无引用时为 0。预览发现问题同样返回 1。
- Ctrl+C 会停止后续下载并尽可能输出已有结果；未处理项保持 `pending`，之后重复命令恢复。不新增同步服务、自动提交或云端删除功能。

## 引用与 Git

- `demo.mp4` 对应 `demo.mp4.txt`；JSON 引用保存格式标识、`access`、稳定 `oss://bucket/key`、固定 HTTPS `url`、字节数、SHA-256，以及服务端提供的可选版本 ID。不是只含 URL 的一行文本。
- Key 默认为 `<项目名>/<随机UUID>/<原文件名>`。例如 `project-a/abc123/demo.mp4`，没有 `cloud-storage-link/` 外层目录。新素材用新 Key；重复操作复用可验证对象，不做跨文件全局去重。
- 固定 URL 不含 Key、签名或到期时间；若返回版本 ID，则带固定的 `versionId` 查询参数。`oss://` URI 用于 SDK 定位，HTTPS URL 用于访问/展示；下载仅信任配置与校验后的 URI，不跟随引用提供的其他地址。
- 兼容缺少 `url` / `access` 的旧 v1 私有引用；旧对象仍使用原 prefix 配置，不自动搬迁。旧通用凭据变量需改为 private 组；原先 `url` 的签名行为现需显式添加 `--signed`。切换 public/private 必须使用对应配置重新上传，不靠修改引用公开旧对象。
- 原文件留在本地；只在所属仓库根 `.gitignore` 增加该文件的精确规则，不批量忽略扩展名。已有规则把引用排除时停止，请人工修正。
- 已被 Git/LFS 跟踪的源文件拒绝处理；迁移、停止跟踪及历史清理需另行授权。
- 自行审查并提交引用与 `.gitignore`。恢复依赖这些文件已保存到 Git、对象仍存在且有读取权限；普通 clone/checkout 不会自动下载。
- 私人网盘采用 Private 仓库与独立 namespace，按现有目录组织引用即可，无需另一套程序。

## 安全与失败恢复

- 上传前后校验文件，传输后比对完整对象 CRC64；下载检查 SHA-256。ETag 不当作内容哈希，HEAD 只用于可达性/大小检查。
- Windows 上传期间以系统文件共享锁禁止源文件被改写；每个 Git 工作树同一时间只允许一个本工具写操作。忽略文件加锁追加，保留原有字节。
- 引用写入采用快照检查和原子替换；不要同时用外部编辑器修改正在更新的引用。它不是面向恶意并发进程的文件系统事务。POSIX 锁属于协作锁，尚未做平台实测。
- 恢复记录和 SDK 上传续传记录位于 Git 内部 `cloud-storage-link/`，不会提交。上传中断或云端已完成但本地登记失败时，修复原因后重复原命令；不会因 403 自动重传，不自动删除孤立对象/分片。
- 下载只流式读取，首版失败后重新下载，不支持下载断点续传。暂存文件位于目标同目录、通过 `.git/info/exclude` 精确排除；正常退出时删除本次暂存文件，进程被强杀可能留有残片与排除记录。
- 引用和 `.gitignore` 不是跨文件事务。部分完成会明确失败，源文件不删；重复命令可补齐登记。成功后仍应检查 Git diff/status。
- 已有目标内容相同则跳过，不同则停止；符号链接、目录联接、越界路径和常见凭据目录被拒绝。文件名与引用元数据同样可能敏感，私有 Bucket 不等于索引可以公开。
- 不自动解冻归档、转换存储类型、同步删除或回收历史对象。备份仍需费用预警、独立副本和定期完整恢复验证。

实现依据：[OSS Python SDK V2](https://github.com/aliyun/alibabacloud-oss-python-sdk-v2)、[分片上传管理器](https://help.aliyun.com/zh/oss/developer-reference/large-file-upload-manager-using-oss-sdk-for-python-v2)、[Object ACL](https://help.aliyun.com/zh/oss/user-guide/object-acl)、[自定义域名访问](https://help.aliyun.com/zh/oss/user-guide/access-buckets-via-custom-domain-names)。
