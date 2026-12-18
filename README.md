# pacman.ltd

个人 Arch Linux 软件包源，托管于 Cloudflare R2。

## 使用方法

### 1. 首次信任公钥并安装 keyring

仓库主密钥指纹：`FA898739089F6E0176BCDB8C7B4C66B707208BD7`（签名子密钥：`766337FBC73CF5D81EDB774EB7037C07DEE2B06E`）。

先临时信任并从仓库安装 `clansty-keyring`：

```bash
# 或下载包后手动签名导入；也可先在 pacman.conf 临时设为 SigLevel = Optional TrustAll 安装 clansty-keyring
sudo pacman -Sy clansty-keyring
```

### 2. 配置 `/etc/pacman.conf`

```ini
[clansty]
SigLevel = Required DatabaseOptional
Server = https://pacman.ltd/archlinux/$arch
```

## 包列表管理

- `pkgs/aur.txt`：同时在 `x86_64` 与 `aarch64` 构建的 AUR `pkgbase`
- `pkgs/x86_64.txt`：仅 `x86_64` 构建的 AUR `pkgbase`
- `pkgs/aarch64.txt`：仅 `aarch64` 构建的 AUR `pkgbase`
- `pkgs/local/<pkgbase>/PKGBUILD`：自研包源码目录
- 支持行内标记 `fix-arch`（如 `pacseek fix-arch`），用于在构建期修正将编译产物错误标为 `arch=('any')` 的上游 PKGBUILD

## 本地命令速查

```bash
# 检查待构建矩阵
python3 -m repo_tool check --allow-missing

# 检查 AUR 传递依赖闭环（优先推荐 -bin 变体）
python3 -m repo_tool check-deps

# 本地构建并投递包到 _incoming/（已软链全局命令 remote-repo-add）
remote-repo-add dist/*.pkg.tar.zst
# 投递并等待 CI 发布完成
remote-repo-add --wait dist/*.pkg.tar.zst
# 仅上传到 _incoming/，暂不触发 publish.yml
remote-repo-add -n dist/*.pkg.tar.zst

# 手动执行发布（消费 _incoming/、签名、更新 DB/files、GC）
python3 -m repo_tool publish

# 全量下载对账并按需重建 DB/files
python3 -m repo_tool reconcile

# 运行测试
python3 -m unittest discover -s tests -v
```

## GitHub Secrets

- `RCLONE_CONFIG`：rclone 配置文件内容（包含 `[r2]` remote，具备桶读写权限）
- `GPG_SIGNING_KEY`：签名子密钥私钥的 base64（`gpg --export-secret-subkeys <KEYID>! | base64 -w0`）
- `GPG_PASSPHRASE`：签名子密钥口令（无口令可留空）
- `GPG_KEY_ID`：签名子密钥指纹或 keyid（可选，也可写死在 `repo.toml`）

## Cloudflare Cache Rules

为自定义域 `pacman.ltd` 配置两条 Cache Rules：

1. **Bypass DB/files**：URL 路径匹配 `/archlinux/*/*.db*` 或 `/archlinux/*/*.files*` → **Bypass cache**
2. **Cache Packages**：URL 路径匹配 `/archlinux/*/*.pkg.tar.zst*` → **Eligible for cache**，Edge TTL 尊重源站或设为 1 年
