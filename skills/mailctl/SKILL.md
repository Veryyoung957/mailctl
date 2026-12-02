---
name: mailctl
description: "Read and send email from the shell via the mailctl CLI (IMAP/SMTP). Use whenever the user wants to check, read, search, summarize or send email — mentioning inbox, mailbox, 收件箱, 邮件, 发邮件, 回信, what came in today, or downloading an attachment. Covers Tencent Exmail (腾讯企业邮), QQ, 163/126, Gmail, Outlook, iCloud and custom IMAP/SMTP, using the accounts already configured on this machine. Prefer this over writing raw imaplib/smtplib code."
---

# mailctl —— 用命令行收发邮件

`mailctl` 是单文件 Python CLI（标准库，无依赖）。这台机器已经配好账号
（`~/.config/mailctl/accounts.json`），所以**不要**自己实现 IMAP/SMTP，也**不要**猜密码。

## 第一步：探活

```bash
mailctl status --probe
```

失败先修账号再往下走。`535` = 腾讯企业邮要用客户端专用密码而非登录密码；
连不上 = 管理员没放行客户端访问或端口被封；`找不到账号` = 让用户自己跑
`mailctl account add`（密码必须他本人输入，不要索要）。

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

0 成功 / 2 配置认证 / 3 找不到 / 4 策略拒绝 / 5 网络。错误在 stderr，也是 JSON。

## 坑

- 文件夹名先 `mailctl folders` 取，别猜；中文名已解码。
- 搜索是本地匹配：先用 `--since` 缩小范围，`--window` 控制扫描上限（默认 300）。
- **发信成功不等于马上能看到**：QQ/企业邮/Gmail/Outlook 的"已发送"由服务器自动保存，
  收件箱投递也可能延迟几分钟（实测约 4 分钟）。不要因此重发。
- 不要用"给自己反复发信"来测连通性，用 `status --probe`。
- SMTP 成功只代表服务器接受，不代表对方收到。

## 文件

工具：`~/My_Projects/rss-widget/tools/mailctl/mailctl.py`（同目录 README 有完整说明）；
配置：`~/.config/mailctl/accounts.json`（600）；审计：同目录 `audit.jsonl`。