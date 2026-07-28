# PROTOTYPE — 易校园扫码授权探针

运行命令：

```bash
python prototypes/shiro_qr_auth/probe.py \
  --public-base http://127.0.0.1:6190 \
  --port 6190
```

## 要回答的问题

易校园官方授权页能否在 App 容器中完成扫码授权，将一次性 `ymCode`
回调到第三方地址，并允许该地址用隔离的服务端会话交换出可用的
`shiroJID`，从而替代手工抓包？

这个探针不会读取或写入插件数据库，也不会覆盖正式凭据。所有状态、授权码和
Cookie 都只保存在当前进程内存中；页面只展示 Cookie 掩码。进程退出后数据立即
消失。

## 状态

- `waiting_scan`：等待使用易校园 App 扫码。
- `callback_received`：已收到官方回调和一次性授权码。
- `exchanging`：正在用隔离会话交换授权码。
- `authorized`：取得临时 `shiroJID`；如提供寝室参数，还会验证一次电费接口。
- `rejected`：官方拒绝回调或授权码交换失败。
- `expired`：二维码超过有效期。

终端中输入 `r` 可生成新的一次性链接，输入 `q` 退出。

## 实验结论（2026-07-28）

结论：扫码授权方案可行。

- 使用易校园 App 扫描官方授权二维码后，第三方 HTTP 回调成功收到
  `errCode` 和一次性 `ymCode`。
- `/app/login/getUser4Authorize` 的交换参数必须使用 `code` 字段，并同时提供
  `userId`、`schoolCode`、`authType` 和 `platform`；直接提交 `ymCode`
  会返回“请重新登录”。
- 正确交换后，隔离的服务端 CookieJar 成功取得临时 `shiroJID`。
- 使用该临时会话调用 `queryRoomSurplus` 成功，证明它可直接替代手工抓包所得
  的会话凭据。
- 实验没有读取、写入或覆盖正式插件凭据，临时 Cookie 在容器销毁时一并消失。

正式接入时应只允许 Dashboard 管理员发起授权，使用高熵一次性状态和短有效期，
禁止记录 `ymCode`/Cookie，并且仅在真实寝室查询验证成功后原子替换现有凭据。
尽管本次 HTTP 回调成功，正式环境仍应使用 HTTPS，避免一次性授权码在公网被截获。
