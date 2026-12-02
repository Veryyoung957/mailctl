---
name: mailctl
description: "Read and send email from the shell via the mailctl CLI (IMAP/SMTP). Use whenever the user wants to check, read, search, summarize or send email — mentioning inbox, mailbox, 收件箱, 邮件, 发邮件, 回信, what came in today, or downloading an attachment. Covers Tencent Exmail (腾讯企业邮), QQ, 163/126, Gmail, Outlook, iCloud and custom IMAP/SMTP. Prefer this over writing raw imaplib/smtplib code or asking for passwords."
---

# mailctl —— 用命令行收发邮件

`mailctl` 是单文件 Python CLI（标准库，零依赖），通过 IMAP 读信、SMTP 发信。
**不要**自己写 imaplib/smtplib 代码，也**不要**向用户索要邮箱密码。

## 先确认装没装、通不通

```bash
mailctl --version || uv tool install git+https://github.com/Veryyoung957/mailctl.git
mailctl status --probe
```

`mailctl` 不存在就先装（`uv tool install` 或 `pipx install`，见仓库 README）。

`status --probe` 失败时先修账号，别急着往下走：

| 报错 | 含义 |
|---|---|
| `535` 认证失败 | 腾讯企业邮要用「客户端专用密码」，不是登录密码 |
| 连不上 | 管理员没放行客户端访问，或端口 993/465 被封 |
| `还没有配置任何邮箱账号` | 让**用户自己**运行 `mailctl account add`（密码必须他本人输入） |

配置在 `~/.config/mailctl/accounts.json`（600），多账号用 `--account <名字>`。

## 读

```bash
mailctl list -n 10                 # 一行一封
mailctl list --unseen -n 20
mailctl search --from billing --since 30d
mailctl search --subject 发票 --since 2026-11-01
mailctl read 12345                 # 默认已去引用块与签名
mailctl read 12345 --no-clean      # 需要原文引用时
mailctl attach 12345 -o ~/Downloads
```

给程序解析一律加 `--json`：`mailctl list --json | jq '.messages[]'`，
正文在 `read --json` 的 `.messages[0].body`。`uid` 是后续操作的句柄。

## 发（有外部副作用）

先预览，用户确认后再发：

```bash
mailctl send --to a@b.com --subject "周报" --body-file report.md --dry-run
mailctl send --to a@b.com --subject "周报" --body-file report.md
```

- 长正文用 `--body-file`；HTML 用 `--html-file`（自动带纯文本版）；`--attach` 可重复。
- 自定义头用 `--header "List-Unsubscribe: <...>"`（可重复）。
- 回复用 `mailctl reply <uid> --body "..."`，自动补 `In-Reply-To`/`References`；`--all` 回复全部。
- 不要自己拼 `From`，账号决定发件人。
- 除非用户明确说"直接发"，否则**必须先 `--dry-run` 把收件人/主题/正文给他看**。

## 整理

```bash
mailctl mark 12345 --read      # --unread / --flag / --unflag
mailctl move 12345 --to Archive
mailctl delete 12345           # 默认只进回收站，可恢复
```

批量前先把命中的 uid 列给用户确认；超过 `max_bulk`（默认 20）封要加 `--yes`；
`--permanent` 需账号策略 `allow_delete=true`。

## 退出码

`0` 成功 / `2` 配置认证 / `3` 找不到 / `4` 策略拒绝 / `5` 网络。
错误在 stderr，也是 JSON（带 `code` 与 `hint`）。

## 坑

- 文件夹名先 `mailctl folders` 取，别猜；中文名已解码。
- 搜索是本地匹配：先用 `--since` 缩小范围，`--window` 控制扫描上限（默认 300）。
- **发信成功不等于马上能看到**：QQ/企业邮/Gmail/Outlook 的"已发送"由服务器自动保存，
  收件箱投递也可能延迟几分钟（实测约 4 分钟）。不要因此重发。
- 不要用"给自己反复发信"来测连通性，用 `status --probe`。
- SMTP 成功只代表服务器接受，不代表对方收到。

## 参考

- 仓库：https://github.com/Veryyoung957/mailctl
- 配置样例：仓库根目录 `config.example.json`