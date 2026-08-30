# git-lfs-r2-proxy

**零依赖**（纯 Python 标准库）的 Git LFS 服务器，后端为 Cloudflare R2（任何 S3 兼容存储均可）。

把 GitHub LFS 换成 R2，摆脱 GitHub 每月 1GB 存储/带宽的免费配额：R2 免费额度 **10GB 存储 + 无限流量**。

- 实现 Git LFS [batch API](https://github.com/git-lfs/git-lfs/blob/main/docs/api/batch.md)，返回 S3 预签名 URL
- 真实文件以 `oid` 为 key 直接存桶里（与 [git-lfs-s3-proxy](https://github.com/twilligon/git-lfs-s3-proxy) 布局兼容，可无缝互切）
- 签名实现（SigV4）已用 AWS 官方 SDK (botocore) 交叉验证，测试见 [`test_sigv4.py`](test_sigv4.py)

## 架构

```
git lfs client ──batch API──▶ 本代理 ──▶ 返回 R2 预签名 URL
                       │
                       └──直接访问 R2 预签名 URL──▶ 上传/下载真实文件
```

代理只处理一次小 JSON（batch 请求），文件传输由客户端直连 R2，因此代理可以放在任何常开机器上，甚至笔记本上。

## 要求

- Python 3.7+，**无第三方依赖**
- 一个 S3 兼容存储（推荐 Cloudflare R2，免费 10GB）

## 快速开始

### 1. 准备 R2

1. Cloudflare → R2 → 创建桶（**不需要**开启 Public Development URL）
2. 桶页面 → Manage R2 API Tokens → 创建 Token（Object Read & Write）
3. 保存 **Access Key ID / Secret Access Key**，记下 S3 endpoint（桶 Settings 里，形如 `<accountid>.r2.cloudflarestorage.com`）

### 2. 启动代理

```bash
python3 proxy.py                # 默认监听 127.0.0.1:8080
# 可选环境变量:
#   LFS_PROXY_HOST=0.0.0.0      # 对外提供服务时放开
#   LFS_PROXY_PORT=9000
```

### 3. 配置 git 仓库

```bash
git config lfs.url 'http://<AK>:<SK>@127.0.0.1:8080/<accountid>.r2.cloudflarestorage.com/<桶名>'
git config lfs.locksverify false
```

URL 格式：`https://<AccessKeyID>:<SecretKey>@<代理地址>/<S3 endpoint>/<桶名>`
（`<AK>:<SK>` 会作为 HTTP Basic Auth 发送给代理，代理用它签名 R2 请求）

### 4. 从 GitHub LFS 迁移到 R2

```bash
git lfs fetch --all          # 先把 GitHub 上的对象拉到本地（备份）
git lfs push --all origin    # 再全部推到 R2
```

### 5. 新环境丝滑 clone

把 lfs.url 写进 `.lfsconfig` 并提交，新机器 clone 后自动从 R2 拉文件：

```bash
git config -f .lfsconfig lfs.url 'http://<AK>:<SK>@<代理地址>/<endpoint>/<桶名>'
git add .lfsconfig && git commit -m "use R2 LFS" && git push
```

新机器上 `git clone <repo>`（需装 git-lfs）→ 文件自动就位。

## 安全

- **凭证在 URL 里**：`lfs.url` 携带 AK/SK，等同桶的访问凭证，请勿公开暴露
  - 本机使用：`127.0.0.1`
  - 跨机器使用：内网 / VPN / SSH 隧道
  - 公网部署：必须套 TLS（nginx/caddy 反代）并加访问控制（如 Cloudflare Access）
- 对象以 `oid` 为 key 存储，未开启桶公开访问时，无凭证无法读取

## 测试

```bash
python3 -m unittest test_sigv4 -v
```

已知答案测试，验证 SigV4 签名与 AWS 官方算法一致（参考向量由 botocore 生成，无第三方依赖）。

手工冒烟测试：

```bash
# 健康检查
curl http://127.0.0.1:8080/

# batch（上传）应返回预签名 PUT URL
curl -u AK:SK -X POST 'http://127.0.0.1:8080/<endpoint>/<桶>/objects/batch' \
  -H 'Content-Type: application/vnd.git-lfs+json' \
  -d '{"operation":"upload","transfers":["basic"],"objects":[{"oid":"<64位hex>","size":100}]}'
```

## 常见问题

**GitHub Actions / CI 拉不到 LFS 文件？**
`actions/checkout` 不认 `.lfsconfig`，需要手动拉取：

```yaml
- run: git lfs fetch --all && git lfs checkout
```

**迁移后 GitHub 的 LFS 配额还在占用？**
GitHub 端旧对象需手动清理：repo Settings → Data usage 尝试删除；不行则删仓重建（如果仓库内容只有文本文件，重建成本很低）。

**和 git-lfs-s3-proxy 有什么区别？**
| | git-lfs-s3-proxy | 本代理 |
|---|---|---|
| 语言/运行时 | JS / Cloudflare Pages | Python / 任意机器 |
| 依赖 | aws4fetch | 零依赖 |
| 部署 | 需要 Cloudflare 账号 | 任何有 Python 的机器 |

**桶里已经用 git-lfs-s3-proxy 存过对象？**
两者对象布局相同（oid 为 key），换代理不需要迁移数据，改一下 `lfs.url` 即可。

## License

[MIT](LICENSE)
