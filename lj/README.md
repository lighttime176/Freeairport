# 轻语机场自动注册（极简版）

需要上传到 GitHub 仓库的文件（共 3 个）：

```
lajiaoyun.py                    # 全部逻辑（注册 + 读验证码 + 取订阅链接）
counter.txt                     # 计数器，可手动改
.github/workflows/run.yml       # GitHub Actions 工作流
```

其他数据都不用上传：

| 数据 | 来源 |
| --- | --- |
| `email.txt`（邮箱池） | 运行时从原仓库 `lighttime176/Freeairport` 在线读取 |
| `ydyp`（163 授权码） | GitHub Secrets |
| `SC_KEY`（微信推送） | GitHub Secrets，可选 |
| 收件邮箱 `IMAP_ADDRESS` | 已在 `lajiaoyun.py` 里明文写死 `luo1764682172@163.com`，无需配置 |

## 使用步骤

1. 新建 GitHub 仓库（空仓库，不要勾 README / .gitignore）。
2. 把上面 3 个文件按原路径上传（用网页上传即可，不需要本地 git）。
3. 仓库 **Settings → Secrets and variables → Actions → New repository secret** 添加：
   - `ydyp`：163 邮箱 IMAP 授权码（必填）
   - `SC_KEY`：微信推送 key（可选，不填就只打印在日志里）
4. **Actions** 页面 → `run_signup` → **Run workflow** → 点绿色按钮。
5. 跑完后在本次运行的 **Artifacts** 下载 `signup-output`，里面有 `results.txt`、`lajiaoyun.yaml` 和截图。
6. 脚本跑成功后会自动把 `counter.txt` +1 并推回仓库；下次再跑自动用下一个邮箱。
   - 你也可以随时手动改仓库里的 `counter.txt` 数字，指定从哪个邮箱开始。
7. 确认没问题后，取消 `run.yml` 里 `schedule` 那两行的注释，开启每 12 小时定时。

## 计数器说明

- `counter.txt` 里是一个从 0 开始的数字，对应邮箱池里的第几个邮箱。
- 当前初始为 `0`，即从 `a1fsdfkk5@outlook.com` 开始。
- 想换起点就直接改这个数字，比如改成 `41` 就从 `f1jkhjk6@outlook.com` 开始（因为跳过了 2 个已用邮箱，索引已前移）。
- 工作流用 GitHub 自带的 `GITHUB_TOKEN` 提交计数，**不需要额外配 TOKEN secret**。

## 已跳过的邮箱

`f1rytym78`、`e1gbfgh55` 是本地已注册成功的，脚本里 `SKIP_EMAILS` 会跳过它们，
所以池子实际从 100 个变成 98 个。要调整可改 `lajiaoyun.py` 顶部的 `SKIP_EMAILS`。

> 订阅链接等同于账号凭证，只作为 Actions 制品上传，不进仓库。不要把 `ydyp` 写进代码或聊天里。
