# clansty 个人 Arch Linux 源 — 设计规格

> 状态：定稿 v0.2
> 目标：从零重建至 `pacman.ltd/`，旧仓库（`arch-build` / `arch-repo-builder` / `archlinux-package-action` / `repo-frontpage`）仅作历史参考。

---

## 1. 目标与非目标

### 目标

1. 一个公开可用的 pacman 源，托管在 Cloudflare R2，通过 `https://pacman.ltd/archlinux/$arch` 提供。
2. 自动构建：AUR 包按列表批量构建，自研包从本仓库 `pkgs/local/` 的 PKGBUILD 构建。
3. 原生支持 `x86_64`（x86-64-v3 基线）与 `aarch64`（`ubuntu-24.04-arm` 原生编译）。
4. DB、`.files` 与包签名，客户端可验签。
5. 本地能把自己 `makepkg` 出来的包投递进源，且不与 CI 冲突。
6. 运维成本极低：无常驻服务、无常驻服务器，核心控制逻辑使用 Python 3 纯标准库实现。

### 非目标（明确不做，避免范围蔓延）

- **不重建官方仓库里的包**：v3 只作用于本仓库自己构建的包。
- **不支持 i686 / loongarch64 / riscv64**。
- **不用网盘 / AList 作为线上源**。
- **不做多镜像分发**：单域名 + Cloudflare Cache Rules。
- **v1 不做前端**：`build-info.json.gz` 照常产出，前端留到后续。
- **不使用 `repo-add --use-new-db-format`**。
- **不做 `aarch64-repack` 通道**：`aarch64` 统一在原生 ARM runner 运行，不再用 x86_64 `--ignorearch` hack。
- **不做 baseline（非 v3）平行源**，但路径位预留。

### 判断依据

主要自用，少量公开使用者。**正确性 > 简单可维护 > 存储成本 > 构建速度**。

---

## 2. 标识与兼容性承诺

| 项 | 值 | 是否可变 |
|---|---|---|
| 仓库名（pacman section） | `clansty` | 一次定死 |
| DB 文件名 | `clansty.db` / `clansty.files`（及对应 `.sig`） | 跟随仓库名 |
| 存储根路径 | `/archlinux/` | 定死 |
| 公开 URL | `https://pacman.ltd/archlinux/$arch` | 定死 |

客户端配置：

```ini
[clansty]
SigLevel = Required DatabaseOptional
Server = https://pacman.ltd/archlinux/$arch
```

---

## 3. 架构

三个角色，职责严格分离：

```text
┌──────────────┐   artifact     ┌────────────────────────────────┐
│   build      │ ─────────────> │                                │
│ (无任何凭证)  │                │  publish（唯一写者，串行）       │
└──────────────┘                │  读 _incoming/ + artifact       │
                                │  签名 / repo-add / 上传 DB / GC  │
┌──────────────┐   只写投递区    │                                │
│ local add-pkg│ ──> _incoming/ ┴───────────────> R2 正式目录 ───┘
└──────────────┘
```

| 角色 | 在哪里跑 | 持有凭证 | 职责 |
|---|---|---|---|
| `check` | GitHub Actions | 无（仅读公开 DB 与 AUR RPC） | 比对版本生成构建矩阵 |
| `build` | GitHub Actions 矩阵 | **无** | `makepkg`，产出 `.pkg.tar.zst` |
| `publish` | GitHub Actions（`concurrency` 串行） | R2 写 + GPG 子密钥 | 消费 artifact 与 `_incoming/`，签名、更新 DB/files、GC、生成 `build-info.json.gz` |
| `add-pkg` | 本地 CLI | R2 写 `_incoming/` + `gh workflow run` | 校验 `.PKGINFO` 并上传包到 `_incoming/` |
| `reconcile` | 本地 CLI（按需手动） | R2 写 + GPG 子密钥 | 全量下载校验并从零重建 DB |

**关键约束：`build` job 不持有任何凭证。** AUR PKGBUILD 在构建期执行任意代码，构建环境不得出现 R2 凭据或签名私钥。

---

## 4. 存储布局

```text
r2://clansty-repo/
├── archlinux/
│   ├── x86_64/
│   │   ├── clansty.db                # 实体 gzip 压缩 tar（与 .sig 配套）
│   │   ├── clansty.db.sig
│   │   ├── clansty.files             # 实体 gzip 压缩 tar（供 pacman -F）
│   │   ├── clansty.files.sig
│   │   ├── *.pkg.tar.zst
│   │   └── *.pkg.tar.zst.sig
│   └── aarch64/
│       └── ...同构...
├── _incoming/                        # 本地 add-pkg 投递区（不区分 arch，由 publish 路由）
│   └── *.pkg.tar.zst
├── _trash/
│   └── <YYYY-MM-DD>/
│       ├── <arch>/                   # GC 移出的超期旧包及 .sig
│       └── _incoming_skipped/        # _incoming/ 中被跳过（如降级/重复）的包
└── build-info.json.gz                # 前端数据源，从 DB 生成
```

R2 不支持软链，正式目录只保留 `clansty.db(.sig)` 与 `clansty.files(.sig)` 实体文件，不再存冗余的 `.tar.gz` 副本。

---

## 5. 权威数据与不变式

**唯一真相是正式目录里的包对象集合；DB 是派生状态；`_incoming/` 是待入库投递队列。**

> **不变式 I1**：某个 arch 的 DB 中出现的每个 `%FILENAME%`，在该 arch 前缀下都真实存在且已有 `.sig`。
> **不变式 I2**：`_incoming/` 清空后，正式目录应存在的新包均已进入对应 arch 的 DB。
> **不变式 I3**：每个 `pkgname` 在 DB 中只有一个条目（最新版）。

推论：
- **I1** ⟹ 上传顺序严格为：包体 → 包 `.sig` → `clansty.db` → `clansty.db.sig` → `clansty.files` → `clansty.files.sig`。
- **I2** ⟹ 仅在包体与 DB/files 全部上传成功后才清理 `_incoming/`；任意步骤中断后重跑皆可幂等收敛。

---

## 6. 发布算法（`_incoming/` 队列模式）

采用 `_incoming/` 队列替代“扫正式目录”，避免在 GC 宽限期内反复下载旧版本包，也避免误将 `repo-remove` 下架的包重新捞回 DB。

```text
python3 -m repo_tool publish [--input-dir <dir>] [--dry-run]

1. 收集待发布包：
   - 列出并下载 R2 `_incoming/` 中所有 *.pkg.tar.*（记录 remote key）
   - 收集 `--input-dir`（CI artifact）中所有 *.pkg.tar.*
2. 读取每个包的 `.PKGINFO`（.zst 用 `zstd -dc` 管道流式解析）：
   - 按 `arch` 路由到目标架构列表（`any` 路由到配置的所有架构；`any_mode=copy` 时共享同一文件）
3. 对每个有待处理包（或需检查 GC）的架构：
   a. 下载现有 `clansty.db` 与 `clansty.files`（本地命名为 `clansty.db.tar.gz` / `clansty.files.tar.gz`，必须同时下载两者，否则 `repo-add` 会丢失旧包的 files 数据；不存在则视为空库）
   b. 用 `vercmp` 与现有 DB 比对：若 DB 中已存在 `>=` 该版本的同 `pkgname`，跳过（防降级、幂等）
   c. 对通过校验的新包生成 `.sig`（若尚无 `.sig`）
   d. 上传包体与 `.sig` 到 `${bucket}/${root}/${arch}/`（`any` 包后续架构优先服务端 `rclone copyto`）
   e. 运行 `repo-add --prevent-downgrade -s -k <KEYID> clansty.db.tar.gz <新包...>`
   f. 按序上传 `clansty.db`、`clansty.db.sig`、`clansty.files`、`clansty.files.sig`
4. 清理 `_incoming/`：
   - 成功入库的 `_incoming/` 对象直接 `deletefile`
   - 因版本 `<=` DB 被跳过的 `_incoming/` 对象移至 `_trash/<YYYY-MM-DD>/_incoming_skipped/`
5. 对所有架构执行 GC（见 §7）
6. 从最新 DB 生成并上传 `build-info.json.gz`
```

### `reconcile` 模式

作为 `python3 -m repo_tool reconcile` 提供，按需本地手动执行（不常驻 runner）：
1. 下载正式目录中所有 `*.pkg.tar.*` 到临时目录；
2. 空库执行 `repo-add` 重建 `clansty.db.tar.gz` 与 `clansty.files.tar.gz`（补齐缺失包签名）；
3. 按 `(name, version, filename)` 与线上 DB 比对；
4. 有差异则上传替换 `clansty.db(.sig)` 与 `clansty.files(.sig)`，并刷新 `build-info.json.gz`。

---

## 7. GC 与容量

```text
引用集 = DB 中所有 %FILENAME%
对 ${root}/${arch}/ 下每个 *.pkg.tar.*（排除 .sig）：
    若 不在引用集 且 last_modified 早于 trash_grace_days 天：
        rclone moveto 该包及同名 .sig 到 _trash/<YYYY-MM-DD>/<arch>/
```

默认 `trash_grace_days = 7`，覆盖客户端在 DB 更新窗口期下载旧包的时差及人工回滚余地。`_trash/` 独立前缀，不参与任何发布或对账扫描。

---

## 8. 签名与信任链

- **离线主密钥**（Certify only）：只在本机离线保存，不进 CI。
- **签名子密钥**（`S`）：导出放 GitHub Secret `GPG_SIGNING_KEY`（base64），口令放 `GPG_PASSPHRASE`。
- CI 在隔离临时 `GNUPGHOME` 中导入私钥，通过 `gpg-preset-passphrase` 预热子密钥 keygrip 口令，使 `repo-add -s -k <KEYID>` 与 `gpg --detach-sign --no-armor` 均可无交互运行。
- 首次信任通过 `https://pacman.ltd` 及 `clansty-keyring` 包完成。

---

## 9. `any` 包与多架构策略

- `any_mode = "copy"`（默认）：2 个架构下直接多存 1 份，对第二个架构使用 R2 服务端 `rclone copyto`，零额外组件与故障面。
- **`x86_64`（x86-64-v3）**：通过 `/etc/makepkg.conf.d/*.conf` 对默认 `CFLAGS`/`CXXFLAGS` 做增量替换（保留 `-D_FORTIFY_SOURCE`、`-fstack-clash-protection` 等官方加固参数），同时设置 `RUSTFLAGS="-C target-cpu=x86-64-v3"`、`GOAMD64=v3`、`-12` 级 zstd 压缩与 `!debug !lto`。
- **`aarch64`**：在 `ubuntu-24.04-arm` 原生跑自建的 `ghcr.io/clansty/archlinuxarm-base-devel:latest`（每周由 `.github/workflows/arm-image.yml` 从官方 `ArchLinuxARM-aarch64-latest.tar.gz` 刷新推送）。

---

## 10. AUR 版本检测与限流规避

- `pkgs/aur.txt`（双架构）、`pkgs/x86_64.txt`、`pkgs/aarch64.txt` 每行一个 `pkgbase`（支持可选 `fix-arch` 标记，用于在构建期覆写错误标为 `arch=('any')` 的包）；`pkgs/local/<pkgbase>/PKGBUILD` 为自研包。
- **AUR 依赖闭环**：不依赖构建期自动编译未知 AUR 依赖，而是通过 `repo_tool check-deps` 扫描非官方传递依赖（优先推荐 `-bin` 变体）并一并纳入仓库列表。
- **Split package 处理**：读取 DB `desc` 中的 `%BASE%` 字段映射回 `pkgbase`，避免子包名与 `pkgbase` 不一致导致重复构建。
- **`-git` 包处理**：使用严格 `vercmp(upstream, db_ver) > 0` 判定，避免因 DB 版本高于 AUR PKGBUILD 静态版本号而在每次 cron 重复编译；需要强制重编 `-git` 包时通过 `workflow_dispatch` 指定 `packages` 或 `force: true`。
- **`OutOfDate` 处理**：AUR `OutOfDate` 非空时仅输出告警，只要版本号高于 DB 依然正常构建。
- **AUR 拉取限流规避**：构建期优先从官方 GitHub 镜像 `https://github.com/archlinux/aur.git` 按单包分支（`--branch <pkgbase> --single-branch --depth 1`）克隆，失败时 fallback 到 `https://aur.archlinux.org/<pkgbase>.git`。

---

## 11. 缓存与 Cloudflare 配置

| 对象 | 对象 `Cache-Control` | Cloudflare Cache Rules |
|---|---|---|
| `clansty.db*` / `clansty.files*` | `no-cache, no-store, must-revalidate` | **Bypass Cache** |
| `*.pkg.tar.zst` / `*.pkg.tar.zst.sig` | `public, max-age=31536000, immutable` | **Eligible for Cache**（Edge TTL 1 年） |
| `build-info.json.gz` | `public, max-age=300` | **Eligible for Cache**（Edge TTL 5 分钟） |

> Cloudflare 默认不缓存 `.zst` 与 `.sig` 后缀，必须配置 Cache Rules 才会真正走边缘缓存。

---

## 12. 测试与上线清单

1. 本地单元测试与离线端到端测试：`python3 -m unittest discover -s tests -v`（假包生成 + 临时 GPG 密钥 + `rclone serve s3`）。
2. 在 Cloudflare 为 R2 桶绑定自定义域 `pacman.ltd` 并配置上述 Cache Rules。
3. 配置 GitHub Secrets：`RCLONE_CONFIG`（或对应的 R2 S3 配置段）、`GPG_SIGNING_KEY`（base64）、`GPG_PASSPHRASE`（可选）。
4. 运行 `arm-image.yml` 生成 `ghcr.io/<owner>/archlinuxarm-base-devel:latest`。
5. 添加首批常用包与自研包，触发 `build.yml` 验证端到端构建、发布与本地 `pacman -Syu` / `pacman -F` 验签。
