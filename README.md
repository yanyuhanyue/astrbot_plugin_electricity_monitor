# 易校园电费监控

`astrbot_plugin_electricity_monitor` 是面向 AstrBot 4.26.7+ 的多会话、多寝室电费监控插件。它通过易校园现有电费接口查询寝室剩余量，并在达到低电量阈值时主动提醒。

## 功能

- Dashboard 支持使用易校园 App 扫码登录，也保留手动导入 `shiroJID` 的备用方式。
- 扫码二维码 5 分钟内有效且只能使用一次；已有订阅时先查询真实寝室，没有订阅时以官方授权成功建立会话作为验证，不会随机查询寝室。
- `ymId` 可选，Dashboard 只返回凭据的掩码状态。
- 成功请求会自动接收服务端 `Set-Cookie` 中滚动更新的 `shiroJID` 并持久化。
- 已有订阅时优先通过实际寝室查询验证登录态，避免 `queryArea` 单独返回 204 造成误判。
- 电量优先读取 `data.surplus`，没有该字段时再兼容旧响应的 `data.amount`。
- 标准电费接口明确报告房间不存在时，自动降级到 ISIMS 接口，并兼容 `soc`、`surplusList[].surplus` 和 `totalSurplus` 等响应字段。
- 当响应同时包含 `data.surplus` 和 `data.amount` 时，`surplus` 作为电量，`amount` 作为余额附加展示。
- 支持校区、楼栋、楼层、房间四级联动，也可直接填写房间接口参数。
- 每个私聊或群聊可以订阅多个寝室，分别设置别名、单位、阈值和查询频率。
- 相同寝室被多个会话订阅时，同一轮只请求一次。
- 首次达到或低于阈值时提醒；恢复到阈值以上后重新布防。
- 低电量提醒会记录最后发送时间和发送错误；旧版本无发送时间的“已触发”状态会在下一轮重新确认。
- 登录态过期后暂停查询，并向指定管理员私聊通知一次。
- SQLite 保存会话、订阅、运行状态和最近 30 天采样。
- Dashboard 展示最新电量、分级诊断和 30 天趋势。
- 30 天趋势达到 5000 个采样后仍始终展示最新数据。
- 上游维护、超时和网络波动记为警告，明确的登录态失效才按登录问题处理。
- Dashboard 支持对当前选中会话发送测试通知，用于排查私聊或群聊主动消息是否可达。
- 新增或修改订阅后立即执行首次查询，无需等待后台调度。
- Dashboard 可将已有寝室订阅复制到另一个私聊或群聊会话。
- Dashboard 默认打开最低电量订阅所在会话，并按低电量优先排序。
- Dashboard 使用 Tailwind CSS 与 shadcn 风格卡片化布局，统一统计、列表、编辑区、趋势图和诊断样式。
- 会话导入会规范化 AstrBot 旧式嵌套 UMO，避免把群号误识别为私聊。
- 校区级联使用 `queryArea.rows[].id` 查询楼栋，兼容同时返回不同 `areaId` 的部署。

## 安装

1. 将整个 `astrbot_plugin_electricity_monitor` 目录放入 AstrBot 插件目录。
2. 安装 `requirements.txt` 中的依赖并重载插件。
3. 先让机器人在目标私聊或群聊中收到一条消息，或在管理页点击“导入已有会话”。
4. 在插件管理页的“登录与通知”中使用易校园 App 扫码登录；也可展开“手动导入 Cookie”填写自己的 `shiroJID`。
5. 逐级选择寝室，或切换到“使用手动参数”填写四个定位代码后保存订阅。

凭据来自用户自己的合法易校园登录会话。扫码登录调用易校园官方授权页，不会绕过验证码、账号权限或证书校验。

### 扫码登录

1. 打开插件页面的“登录与通知”，点击“生成二维码”。
2. 页面会先从当前浏览器访问扫码回调地址，确认端口映射、反向代理和 CORS 正常后才生成二维码。检测失败不会创建扫码任务，并会直接显示 Docker 映射或 HTTPS 反向代理提示。
3. 使用易校园 App 内的扫一扫完成授权。
4. 页面会自动显示“已扫码”“正在验证”和“登录成功”；二维码图片在轮询期间不会刷新，流程成功、失败或过期后会自动移除。
5. 若已有寝室订阅，插件会先用隔离的临时会话查询真实寝室；没有订阅时以官方授权交换成功并建立会话作为验证。扫码响应中的 `ymId` 会与 `shiroJID` 一并保存。若官方授权成功但寝室仅因非认证类接口错误无法查询，登录仍会完成并给出“寝室暂未验证”警告；明确的登录态失效仍会拒绝本次授权。

首次安装时不会随机查询寝室：房间代码与学校、楼栋和楼层绑定，随机请求既无法可靠验证，也可能查询错误房间。首次扫码登录成功后，再选择自己的寝室并保存订阅；保存时会立即执行第一次真实寝室查询。

插件内置一个只接收易校园回调的轻量监听器，默认监听 `0.0.0.0:6190`。Docker 部署时需要将容器 TCP 6190 端口发布到宿主机，例如配置 `6190:6190`。留空 `qr_callback_public_url` 时，插件会按当前 Dashboard 主机名和该端口生成 HTTP 回调地址。端口 5000 保留给常用的 `meme_manager` 管理后台，避免两个插件争用同一监听端口。

Docker Compose 示例（合并到现有 AstrBot 服务的 `ports` 中）：

```yaml
services:
  astrbot:
    ports:
      - "6185:6185"
      - "6190:6190"
```

如果修改 `qr_callback_port`，AstrBot 保存配置后会热重载插件并改为监听新端口；Docker 端口映射或反向代理上游也必须同步调整。生成二维码前的失败提示会显示当前实际配置端口，不会固定提示 6190。

公网使用建议给回调端口配置 HTTPS 反向代理，然后在插件配置中把 `qr_callback_public_url` 设为外部地址，例如：

```text
https://bot.example.com/electricity-qr
```

反向代理应将此前缀转发到插件监听器，并去掉 `/electricity-qr` 前缀，使外部的
`/electricity-qr/electricity-monitor/qr/callback/...` 对应内部的
`/electricity-monitor/qr/callback/...`。回调只接受当前内存中的高熵一次性
`state`，不会记录授权码或 Cookie；任务过期、被替换或已经使用后会拒绝重复回调。
公开的健康检查地址只返回固定服务标识，不读取或修改登录态；它用于生成二维码前的浏览器可达性检测。

### 扫码故障排查

- 点击“生成二维码”后提示回调地址不可访问：检查 Docker 是否发布了页面提示的实际端口，以及服务器防火墙或安全组是否允许访问；使用反向代理时检查上游端口和路径重写。
- 页面提示“当前回调使用 HTTP”只是安全建议，不代表本次扫码失败。公网部署仍建议使用 HTTPS，并在 `qr_callback_public_url` 填写外部完整地址。
- 若扫码后停在“未建立 `shiroJID` 会话”，请确认插件已更新到 v1.5.1 或更高版本并完成热重载；插件会直接接收授权响应下发的 `shiroJID` 和 `ymId`，再验证真实寝室。
- 流程成功、失败或过期后二维码自动消失属于正常行为；需要重试时点击“重新生成”。
- 首次安装没有寝室订阅时不会随机查询房间。扫码登录成功后，请按校区、楼栋、楼层和房间选择自己的寝室，保存时会立即执行真实查询。

### 获取 shiroJID

扫码不可用时，`shiroJID` 仍可通过 HttpCanary 抓取自己设备上的易校园电费请求获取。打开易校园并进入电费页面后，在 HttpCanary 的抓包列表中找到
`application.xiaofubao.com` 相关请求，进入请求详情，在 `Cookie` 字段里复制
`shiroJID=...` 的值，或直接复制整段 Cookie 粘贴到插件管理页。

请只抓取自己账号的合法登录会话，不要公开或分享 `shiroJID`，它等同于一段短期登录凭据。

![HttpCanary 获取 shiroJID 示例](docs/assets/httpcanary-shirojid.jpg)

`shiroJID` 输入框可粘贴纯值、`shiroJID=...` 或完整 Cookie 文本；插件只会
提取并保存 `shiroJID`。接口返回 `success=true` 时，如果响应包含新的
`shiroJID`，插件会自动续存并用于下一次查询。`204 请重新登录` 等失败响应
附带的匿名 Cookie 会被忽略，不会覆盖最后一次有效登录态。

`ymId` 与 `areaId` 不是同一个参数。若 `queryRoomSurplus` 请求没有携带
`ymId`，留空即可。手动房间参数示例：

```text
areaId=2510120172541411338
buildingCode=39
floorCode=71
roomCode=12598
platform=YUNMA_APP
```

`platform` 由插件固定为 `YUNMA_APP`，无需在页面填写。仅保存
`shiroJID` 时，若校区接口无法验证，页面会保持“待验证”；保存寝室后点击
“立即查询”，成功取得电量即会把登录态标记为有效。

## 命令

```text
/电费
/电费 查询 [寝室别名]
/电费 状态
/电费 监控 开|关 寝室别名
/电费 阈值 寝室别名 数值
/电费 频率 寝室别名 分钟
```

私聊用户可以管理自己的订阅；群聊仅群主、群管理员或 AstrBot 管理员可以修改。

## 默认行为

- 默认阈值：`20`
- 默认单位：`度`
- 默认查询频率：15 分钟
- 单订阅允许范围：5–1440 分钟
- 易校园请求全局串行，最小间隔 2 秒
- 历史数据保留 30 天

接口当前使用：

```text
https://application.xiaofubao.com/app/electric/queryArea
https://application.xiaofubao.com/app/electric/queryBuilding
https://application.xiaofubao.com/app/electric/queryFloor
https://application.xiaofubao.com/app/electric/queryRoom
https://application.xiaofubao.com/app/electric/queryRoomSurplus
https://application.xiaofubao.com/app/electric/queryISIMSRoomSurplus
```

易校园接口并非公开稳定 API。若字段或路径发生变化，插件会停止该轮查询并在诊断页记录错误，不会伪造电量。
