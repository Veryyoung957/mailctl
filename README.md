# mailctl

**给人和 AI agent 用的邮件命令行。** IMAP 读信、SMTP 发信，单文件、**零第三方依赖**
（只用 Python 标准库），支持腾讯企业邮、QQ、163/126、Gmail、Outlook、iCloud 和任意自建服务器。

```
$ mailctl list -n 3
*     1925 11-27 14:20  Alex Smola         | Re: [d2l-ai/d2l-en] Fix ProgressBoard label…
*     1921 11-27 00:19  Steam              | 您 Steam 愿望单上的 Cuphead 正在特卖！
      1919 11-24 14:49  Steam              | 您 Steam 愿望单上的 LYNE 正在特卖！
```

## 为什么又一个邮件 CLI

- **agent 友好**：每个命令都有 `--json`，错误也走 JSON 到 stderr，退出码可分支。
- **省 token**：列表一行一封；`read` 默认去掉引用块和签名。
- **默认安全**：读信用 `BODY.PEEK` 不会把邮件标记已读；删除只进回收站；批量要 `--yes`。
- **真的能连中文邮箱**：IMAP modified UTF-7 文件夹名、GB2312 头、无 `Date` 的副本都处理了。

## 安装

需要一个 Python 3.10+（系统自带即可，无需 pip 依赖）。

### uv（推荐）

```bash
uv tool install git+https://github.com/Veryyoung957/mailctl.git
```

装完 `mailctl` 就在 `~/.local/bin`（uv 会管理独立环境并放进 PATH）。
如果提示找不到命令，把 `~/.local/bin` 加进 PATH 或运行 `uv tool update-shell`。

### pipx

```bash
pipx install git+https://github.com/Veryyoung957/mailctl.git
```

### 系统级安装（所有用户可用）

```bash
sudo uv tool install --system git+https://github.com/Veryyoung957/mailctl.git
# 或者
sudo pipx install --global git+https://github.com/Veryyoung957/mailctl.git
```

装到 `/usr/local/bin/mailctl`，`sudo` 用户也能跑。

### pip

```bash
pip install --user git+https://github.com/Veryyoung957/mailctl.git
```

### 从源码（开发用）

```bash
git clone https://github.com/Veryyoung957/mailctl.git
cd mailctl
uv venv && uv pip install -e .
.venv/bin/mailctl --version
```

## 快速开始

```bash
mailctl account add        # 交互式：地址 → 服务商预设 → 密码（不回显）
mailctl status --probe     # 真连一次 IMAP/SMTP
mailctl list -n 10
```

配置写在 `~/.config/mailctl/accounts.json`，权限 600。密码也可以用
`password_cmd`（如 `pass show mail/work`）或 `password_env` 代替明文，
见 [config.example.json](config.example.json)。

### 腾讯企业邮

选预设 `exmail` 即自动填好 `imap.exmail.qq.com:993` 和 `smtp.exmail.qq.com:465`。

三道开关缺一不可：

1. **管理员**：企业微信管理端 → 协作 → 邮件 → 安全管理 → 客户端访问权限，放行该成员。
2. **成员**：网页版企业邮箱 → 设置 → 收发信设置 → 开启 IMAP/SMTP。
3. **若开了「安全登录」**：设置 → 邮箱绑定 → 生成**客户端专用密码**，客户端填这个。

`535` 认证失败基本都是第 3 条踩了坑（用了登录密码）。

## 常用命令

```bash
# 读
mailctl folders                              # 文件夹与未读数（中文名已解码）
mailctl list -n 10                           # 最近 10 封
mailctl list --unseen -n 20
mailctl search --from billing --since 30d
mailctl search --subject 发票 --since 2026-11-01
mailctl read 12345                           # 自动去引用与签名
mailctl read 12345 --no-clean --max 4000
mailctl attach 12345 -o ~/Downloads

# 发（发信前先 --dry-run 预览）
mailctl send --to a@b.com --subject "周报" --body-file report.md --dry-run
mailctl send --to a@b.com --subject "周报" --body-file report.md --attach report.pdf
mailctl reply 12345 --body "收到，谢谢"
mailctl reply 12345 --all --body "..."
mailctl forward 12345 --to c@d.com

# 整理
mailctl mark 12345 --read
mailctl move 12345 --to Archive
mailctl delete 12345                         # 只进回收站
mailctl audit -n 20                          # 操作记录
```

`--json` 用于程序消费：

```bash
mailctl list -n 5 --json | jq '.messages[] | {uid, subject, from: .from.address}'
mailctl read 12345 --json | jq -r '.messages[0].body'
```

## 给 agent 用

仓库自带一个 Agent Skill，装上之后 agent 就知道怎么用它（什么时候必须先 `--dry-run`、
退出码含义、常见坑）：

```bash
mkdir -p ~/.dsh/skills/mailctl
curl -fsSL https://raw.githubusercontent.com/Veryyoung957/mailctl/main/skills/mailctl/SKILL.md \
  -o ~/.dsh/skills/mailctl/SKILL.md
```

Claude Code / 其他支持 Agent Skills 的宿主把路径换成对应的 skills 目录即可。

## 安全默认值

| 行为 | 默认 |
|---|---|
| 读信 | `BODY.PEEK`，不会标记已读 |
| 发信 | 可 `--dry-run`；`policy.allow_send=false` 可整号禁止 |
| 删除 | 只移到回收站；永久删除需 `policy.allow_delete=true` + `--permanent` |
| 批量 | 超过 `policy.max_bulk`（默认 20）封需 `--yes` |
| 密码 | 不打印、不写日志；`status` 显示打码 |
| 审计 | 发信/移动/删除写 `audit.jsonl`（与配置同目录），不记正文 |

退出码：`0` 成功 / `2` 配置认证 / `3` 找不到 / `4` 策略拒绝 / `5` 网络。

## 已知坑（都是实测来的）

1. **QQ / 企业邮的 IMAP `SEARCH FROM/SUBJECT` 对已投递邮件不可靠**，常返回空。
   所以文本匹配在本地做：先用 `SINCE/UNSEEN` 缩小范围，再批量拉邮件头过滤。
2. **`APPEND` 到「已发送」在 QQ 上三次只落一次**。而这些服务商本来就会把 SMTP
   发出的邮件自动存进已发送，所以预设 `save_sent: "auto"` 不 APPEND，避免重复副本；
   只有自建服务器（`custom`）才是 `"append"`。
3. **中文文件夹名是 IMAP modified UTF-7**（`&UXZO1mWHTvZZOQ-` = 其他文件夹），已内置编解码。
4. **邮件头 charset 常是 `unknown-8bit` / `gb2312`**，按 utf-8 → gb18030 → big5 回退解码。
5. **副本可能没有 `Date` 头**，用服务器 `INTERNALDATE` 兜底。
6. **发信成功不等于马上能看到**：QQ 自发实测延迟约 4 分钟才出现在收件箱，
   期间既不在 INBOX 也不在已发送，容易误判成发丢了。别因此重发。
7. SMTP 成功只代表服务器接受，不代表对方真的收到。

## 局限

- 只支持 IMAP/SMTP；不支持 Exchange EWS、Microsoft Graph、POP3。
- 附件整体读入内存，超大附件会占内存。
- 不做 IMAP IDLE 推送；需要新邮件提醒请自己定时 `mailctl list --unseen`。
- 搜索受 `--window`（默认 300 封）限制，超大邮箱请配合 `--since`。

## License

MIT