# 探针接口文档 v2.13

## 基础信息

- **设备端监听**: TCP `0.0.0.0:21104`（`DFM-probe/DFMProbe.apk`，`ProbeService`）
- **启动方式**: 显式广播 `com.dfm.probe.START` 拉起 `StartReceiver` → `startForegroundService`；服务常驻监听 21104，不 force-stop
- **帧协议**: 见同目录 `probe与service通讯协议.md`
- **设备端源码**: `DFM-probe/java/com/dfm/probe/ProbeService.java`（下文简称 `ProbeService.java`）、`DFM-probe/java/com/dfm/probe/StartReceiver.java`、`DFM-probe/java/com/dfm/probe/JsEngine.java`（JS 脚本引擎，v2.13）
- **PC 侧源码**: `DFM-probe/pc/probe_test.py`
- **适用构建**: 保留 `CMD_HEARTBEAT (0x00)`、`CMD_TTS (0x01)`、`CMD_DEVICE_INFO (0x02)`、串口会话
  `CMD_SERIAL_OPEN (0x04)` / `CMD_SERIAL_READ (0x03)` / `CMD_SERIAL_SEND (0x05)` /
  `CMD_SERIAL_CLOSE (0x07)`、shell 执行 `CMD_SHELL (0x08)`、屏幕截图 `CMD_SCREENSHOT (0x09)`、
  摄像头拍照 `CMD_CAMERA (0x0A)`、无障碍设置页跳转 `CMD_ACCESSIBILITY_SETTINGS (0x0B)`、
  无障碍组件树 `CMD_ACCESSIBILITY_TREE (0x0C)`、无障碍点击 `CMD_ACCESSIBILITY_CLICK (0x0D)`、
  使用 2 字节长度帧协议的 `DFMProbe.apk`
- **范围**: 本文只描述本仓库代码可验证的接口（设备端帧命令字、PC 侧联调脚本）；`DFM-service` 的 HTTP 端点源码不在本仓库，不在本文范围内
- **行号引用**: 下文的心跳 / TTS / 设备信息章节行号以 v2.3 源码为准；v2.4 串口会话实现位置见
  `ProbeService.java` 的 `serialOpen()` / `serialRead()` / `serialSend()` / `serialClose()`、
  `SerialSession` / `SerialReadTask` / `SerialSendTask` 内部类与 `buildSttyCommand()` / `hexToBytes()`。

> v2.0 删除了旧业务命令字 `0x01`~`0x05`、`0x07`（PING / ECHO / TTS / INFO / QUIT / DEVICE_INFO），
> 业务命令字重新编号为 `0x00` 心跳、`0x01` TTS；v2.1 新增 `0x02` 设备详细信息（返回设备基础信息、
> 串口 / 摄像头 / 外设列表）；v2.2 新增 `0x03` 串口读取（打开指定串口按波特率读取数据），
> 并补充 `0x03` 真机实测返回、刷卡模块数据帧解析（见 `3.4`）与实机验证记录（见 `五`）。
> v2.3 按当时源码逐条校对行号引用与错误码，并收敛范围：移除 `DFM-service` HTTP 端点章节，
> 接入方式改为按 `ProbeService.java` / `pc/probe_test.py` 取证。
> v2.4 按 `串口助手-反编译说明.md` 把串口读取改为**设备端会话 + PC 轮询**：`0x04` 打开串口并起
> 后台读线程、`0x03` 取会话缓冲增量、`0x05` 单次/循环发送、`0x07` 关闭；接收与发送均不做帧解析，
> Hex/Txt 原样显示。`3.4` 与「四」「五」已按新语义重写，历史实机记录保留并标注。
> v2.5 新增 `0x08` shell 命令执行（PC 下发命令、设备端 `sh -c` / `su 0 sh -c` 执行并回传输出）、
> `0x09` 屏幕截图（`screencap`，直连被拒自动回退 `su`）、`0x0A` 摄像头拍照（camera2 无预览 JPEG，
> CAMERA 权限由 PC 端 `pm grant` 预授予）。帧层保持不变，新增命令字仅新版 APK 支持。
> v2.5 补充（PC 侧 HTTP 层，帧协议不变）：新增 `POST /api/probe/cameras`（复用 `0x02` 返回摄像头列表），
> `POST /api/probe/capture` 的 `kind=photo` 改为由服务端读成 base64 后立即删除设备端照片（见 `3.7`）。
> v2.6 新增 `0x0B` 跳转系统无障碍设置页、`0x0C` 返回无障碍服务采集的当前窗口组件树
> （节点数上限 150，超出置 `truncated`；`0x0C` 需在设备端手动启用「DFM Probe」无障碍服务，
> 见 `3.8` / `3.9`）。
> v2.7 新增 `0x0D` 无障碍点击：设备端按 `id`（精确）/`text`（包含）/`desc`（包含）匹配组件树节点，
> 直接执行 `ACTION_CLICK`（不走坐标注入；节点不可点击时经 `dispatchGesture` 在节点中心坐标派发点击兜底），见 `3.10`。
> **v2.15 起匹配规则变更**：`id` 仍精确；`text`/`desc` 无通配符时精确相等（不再包含匹配，避免「设置」误点「其他设置」），含通配符时整串 glob 匹配（`*` 任意多字符、`?` 单字符、`[abc]` 任一字符、`{a,b}` 任一选项）；找不到匹配节点直接回 `404`，不再坐标兜底（见 `3.10`）。
> v2.8 新增设备端离线脚本三命令字 `0x0E` / `0x0F` / `0x10`（`ScriptEngine.java`）：PC 侧把
> 模拟脚本导出 zip 经 `adb push` 送到设备固定地址 `files/script_in/`，设备端解压到
> `files/script_store/{脚本名}/`、列出已导入脚本、离线执行并返回逐步骤成败日志；
> `waitFor`（模板匹配）设备端不支持，遇到时明确报错，见 `3.11`。
> v2.12 移除摄像头画面替换/恢复整条链路：探针页「替换摄像头画面 / 恢复真实画面 / 相机列表」
> 按钮删除，`0x11` / `0x12`（及响应帧 `0x91` / `0x92`）、`camReplace` / `camRestore` 脚本步骤、
> `/api/probe/cam-replace` / `/api/probe/cam-restore`、素材上传/列表端点全部下线；
> `POST /api/probe/cameras` 后端保留（拍照选摄像头仍在用），探针页不再有独立「相机列表」入口。
> 帧层不变。
> v2.13 新增设备端 JS 脚本引擎（方案3 P0，见 `docx/脚本方案3-设备端JS执行设计.md`）：
> 内嵌 Rhino 1.8.1 解释模式（`classes2.dex` + 本地化 properties + `assets/dfm.js` 运行时），
> 新增 `0x13` 执行 JS 脚本 / `0x14` 停止（响应帧 `0x93` / `0x94`，见 `3.12`），
> service 新增 `/api/probe/script-run-js` / `/api/probe/script-stop`。已真机端到端验证。
> 帧层（2 字节长度、ACK、CRC、去重、超时）保持不变，
> 但**命令字不兼容旧版 APK / service / PC 脚本 / 前端**，必须一起升级。
> v2.14 脚本方案3全面落地（P1/P2/P3 完成）：JSON→JS 编译器上线，模拟脚本页
> 「▶ 执行」改走「编译→推送到设备→0x13 执行」链路（`/api/device/script/run-js`），
> 设备端支持模板匹配 waitFor / condition-template / 中文输入；**旧 JSON 脚本引擎
> 与 `0x10` CMD_SCRIPT_RUN 删除**（设备端收到回 `unknown cmd`），`0x0E` 仅认
> `script.js`、`0x0F` 仅列含 `script.js` 的目录，导出包签名机制退役（见
> `docx/脚本方案3-设备端JS执行设计.md` §5）；探针页「导入脚本/设备脚本列表/
> 执行设备脚本」三按钮删除。
> v2.15 无障碍点击匹配规则变更：`0x0D` 的 `text`/`desc` 由包含匹配改为精确相等 + 通配符
> （`*` `?` `[abc]` `{a,b}`，整串匹配），找不到节点直接 `404`；PC 端 `accClick` 步骤
> 多轮降级与坐标兑底删除（见 `3.10`）。
> v2.16 无障碍组件树窗口源变更：`0x0C`/`0x0D` 由 `getRootInActiveWindow()`（焦点活动窗口，
> 弹窗型独立窗口盖在主窗口上时焦点仍留在主窗口，导致弹窗内容抓不到）改为 `topWindowRoot()`
> ——遍历 `getWindows()` 取**最顶层应用窗口**（无障碍服务开启
> `flagRetrieveInteractiveWindows`，XML 与 `onServiceConnected()` 双保险）；无可用窗口回退
> 旧逻辑。弹窗/对话框内容现在可被抓到与点击（已在真机验证）。
> v2.17 无障碍点击新增重名控件定位三参数（`0x0D` 请求与应答、`0x0C` 树查找同步支持）：
> `index`（同条件命中多个节点时取第 N 个，`0`=首个、负数倒数 `-1`=最后一个，缺省 `0` 完全兼容旧行为）、
> `withinId`（可选容器 resource-id，先定位容器节点再只在容器子树内匹配，容器不存在回 `404`），
> 应答 `data` 新增 `matchCount`（本次条件命中总数，歧义检测用）；另新增 `dryRun`
> 调试参数（只定位计数不点击，返回 `targetBounds`）。典型场景：列表页 N 张菜品卡共用
> `…:id/add`，用 `index` 定点、`withinId` 圈定弹窗/容器范围（见 `3.10`）。
> v2.18 `index` 支持文本与关键字（APK 无改动，展开在 PC 端/设备端 JS 引擎完成）：
> 脚本步骤/条件的「命中序号」可填整数、整数字符串（`"2"`、`"-1"`）或含关键字文本
> （如 `{执行次数}`、`{执行轮数}`），随执行进度递增（典型：配合执行次数=12 逐个点击
> 列表项）；非法值回退 `0`。JS 宿主函数 `accClick` 的 `index` 同样支持关键字
> （设备端运行期 `__accIdx` 展开；直发 `0x0D` 帧仍要求数字）。
> v2.20 兼容性修复三则：① `0x09` 截屏 `su` 兜底增强——部分固件（高通 msm8953）的
> `su` 只支持 `su <uid> <cmd>` 形式（不支持 `-c`），且 `/dev` 下 root 产物 `0644`
> 应用读不了；改为 root 截到 `/dev` 后由 root 拷进应用外部目录并 `chmod 666` 再改名，
> 应用直接可读。若设备 SELinux 连 `untrusted_app` 域执行 `su` 都拦截（如该固件
> `su_exec` 仅对 `shell` 域开放），设备端两条路线均不可用——此时 `DFM-service`
> `/api/probe/capture` 自动改用 PC 端 `adb exec-out screencap -p` 兑底（`via:"adb"`，
> PNG base64 直接放进应答，见 `3.6`）。② 设备端 JS 手势坐标钳制——录制回放跨分辨率
> （横屏录制竖屏回放）可能出现负坐标，无障碍手势 `Path` 不接受负坐标（抛
> `Path bounds must not be negative`）；`tap/swipe/longpress` 坐标先钳制到屏幕边界
> （滑出屏外的语义即滑到边缘），`Path` 构建仍失败时回退 root `input`。③ 404 报错
> 附前台标识——`0x0D` 找不到节点/容器/序号越界的 404 文案末尾追加
> `（当前前台: <topActivity>）`，一眼看出点的时候界面不在目标页。
> v2.21 新增 `0x15` 文本操作（见 `3.13`）：对当前焦点输入框执行无障碍文本操作
> （清除/全选/复制/剪切/粘贴/光标到行首/行尾/删前一行），解决纯 keyevent 无法
> 合成 Ctrl/Shift 选区操作的问题（Android 9/11 `input` 无 keycombination）。
> 注意：部分 ROM 的自定义输入框不支持 `ACTION_SET_SELECTION`/`CUT`/`COPY`
> （实测 ztl 自定义 EditText），设备端自动回退 `ACTION_SET_TEXT` 重写（清除/删除类）；
> WebView 网页输入框（chromium 虚拟节点）普遍不支持这些 ACTION，操作会失败。

---

## 统一规范

### 请求方式

设备端不提供 HTTP 接口。PC 侧作为 TCP 客户端主动连入 `0.0.0.0:21104`，按帧协议发送一帧业务帧；
数据区为 UTF-8 JSON **对象**。组帧与停等 ACK 的参考实现见 `pc/probe_test.py` 的
`pack_frame`（`pc/probe_test.py:65-71`）与 `call`（`pc/probe_test.py:131-166`）。

### 状态码说明

帧数据区信封的 `code`：`200` 成功 / `400` 请求参数错误 / `500` 设备端内部错误。

### 帧数据区请求格式

设备端接收的数据区为 UTF-8 JSON **对象**（不能是数组 / `null` / 基本类型），单帧最多 65535 字节。
不是合法 JSON 对象的帧直接丢弃且不回 ACK。各命令字的请求字段见「三、命令字与参数规范」。

### 帧数据区返回格式

设备端应答数据区采用统一 `{code,message,data}` 信封，
由 `ProbeService.java:341-356` 的 `ok()` / `fail()` 统一生成，所有命令字（含未知命令与超长兜底）不再使用 `ok` 布尔字段：

**成功**:

```json
{
  "code": 200,
  "message": "success",
  "data": {}
}
```

**失败**:

```json
{
  "code": 400,
  "message": "错误信息",
  "data": null
}
```

**字段说明**:

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `code` | int | `200` 成功 / `400` 请求参数错误 / `500` 设备端内部错误 |
| `message` | string | 成功固定 `success`；失败为具体错误原因 |
| `data` | object \| null | 成功为该命令字的业务数据对象；失败固定 `null` |

失败时 `data` 固定为 `null`（`JSONObject.NULL`），不省略、不替换成空对象。

### 帧交互流程

业务帧（`0x00`、`0x01`、`0x02`、`0x03`）校验通过先回 ACK（`0x06`），再回同帧序响应帧；
响应帧命令字 = `请求命令字 | 0x80`，不要求 ACK。未知命令字回 `0xFF CMD_ERROR`。
CRC 错或长度非法的帧直接丢弃且不回 ACK；同一帧序重复帧只回 ACK、不重复执行业务。
长度字段为 2 字节、低字节在前，单帧数据区 **最多 65535 字节**。

---

## 一、接入方式与 PC 侧调用

本仓库不提供 HTTP 接口：设备端只暴露一个 TCP 帧接口，PC 侧参考实现为 `pc/probe_test.py`。
以下各项均可由本仓库源码核对。

### 1. 设备端接入

| 项 | 值 | 源码依据 |
| --- | --- | --- |
| 监听 | `0.0.0.0:21104`，`SO_REUSEADDR` | `ProbeService.java:55`、`ProbeService.java:135-139` |
| 启动 | `adb shell am broadcast --include-stopped-packages -n com.dfm.probe/.StartReceiver -a com.dfm.probe.START` | `AndroidManifest.xml:24-31`、`StartReceiver.java:23-30`、`pc/probe_test.py:225-228` |
| 前台服务 | `startForeground` 常驻通知、`START_STICKY` + `BOOT_COMPLETED` 开机自启 + 60s `AlarmManager` 看门狗；广播幂等，`running` 标志避免重复 bind | `ProbeService.java:86-94`、`StartReceiver.java:33-62` |
| USB 接入 | `adb forward tcp:<随机本地端口> tcp:21104`，结束 `--remove` | `pc/probe_test.py:238-250`、`pc/probe_test.py:367-368` |
| 网络接入 | `deviceId` 含 `:` 时直连 `<设备IP>:21104` | `pc/probe_test.py:233-236` |
| 连接模型 | 每连接一个线程、连接内串行；无关闭连接命令字，PC 主动断开后 `ServerSocket` 继续 accept | `ProbeService.java:140-145`、`ProbeService.java:162-184`、`ProbeService.java:250-281` |

### 2. 帧结构

`AA 55 | 帧序(1B) | 长度(2B，低字节在前) | 命令字(1B) | 数据区 | CRC16(低字节在前)`

| 字段 | 长度 | 说明 |
| --- | --- | --- |
| 帧头 | 2B | 固定 `AA 55` |
| 帧序 | 1B | 0~255 循环；同帧序重传只回 ACK、不重复执行业务 |
| 长度 | 2B | 低字节在前，等于数据区字节数，`MAX_DATA = 65535` |
| 命令字 | 1B | 见「二、帧命令字总表」 |
| 数据区 | N B | UTF-8 JSON 对象，最多 65535 字节 |
| CRC16 | 2B | Modbus，低字节在前；覆盖 `帧序 + 长度(2B) + 命令字 + 数据区` |

组帧 / CRC / 长度上限见 `ProbeService.java:56`、`ProbeService.java:615-636`、`ProbeService.java:639-652`；
PC 侧对拍实现见 `pc/probe_test.py:52-71`、`pc/probe_test.py:74-128`。
ACK 帧为 `AA 55 <同帧序> 00 00 06 <crc_lo> <crc_hi>`（空数据区，`ProbeService.java:262-270`）。

### 3. PC 侧参考实现 `pc/probe_test.py`

命令行参数（`pc/probe_test.py:186-199`）：

| 参数 | 默认值 | 作用 |
| --- | --- | --- |
| `--device` | `192.168.0.59:5555` | 含 `:` 视为网络设备（直连 21104），否则 USB 设备自动 `adb forward` |
| `--apk` | 工程根目录 `DFMProbe.apk` | 指定要安装的 APK |
| `--timeout` | `130.0` | 响应帧等待秒数，需覆盖 TTS 初始化 30s + 朗读 60s |
| `--skip-install` | 关 | 跳过 `adb install -r` |
| `--tts-text` | `设备语音测试` | 自定义朗读文本 |

关键函数：

| 函数 | 位置 | 作用 |
| --- | --- | --- |
| `crc16_modbus(data)` | `pc/probe_test.py:52-62` | CRC16-Modbus，与设备端 `crc16` 一致 |
| `pack_frame(seq, cmd, data)` | `pc/probe_test.py:65-71` | 组帧；数据区 > 65535 字节抛 `ValueError` |
| `FrameReader.read_frame(timeout)` | `pc/probe_test.py:81-97` | 增量解帧入口 |
| `FrameReader._try_parse()` | `pc/probe_test.py:99-128` | 粘包 / 半包 / CRC 错帧重同步 |
| `call(reader, conn, seq, cmd, obj, resp_timeout)` | `pc/probe_test.py:131-166` | 停等 ACK（`ACK_TIMEOUT = 0.2`、`MAX_RETRY = 3`，最多共发 4 次），再取同帧序响应帧 |
| `adb(device, *args, timeout=60)` | `pc/probe_test.py:43-49` | 执行 `adb -s <device> ...` |
| `connect_with_retry(host, port, attempts=10, interval=0.3)` | `pc/probe_test.py:174-183` | START 广播异步，短暂重试等待服务 bind |

调用时 `cmd` 取「二、帧命令字总表」的 PC→设备命令字，`obj` 按「三、命令字与参数规范」填请求对象；
`call` 返回设备端应答 JSON 的 Python 对象（`pc/probe_test.py:166`）。
脚本为一次性联调测试，成功退出码 `0`、失败 `1` 并打印 `FAIL: ...`（`pc/probe_test.py:362-370`）；
测试结束不 force-stop，服务继续监听。各命令字的实际调用位置：`0x00` → `pc/probe_test.py:265-273`、
`0x02` → `pc/probe_test.py:275-286`、`0x03` → `pc/probe_test.py:288-312`、
`0x01` → `pc/probe_test.py:314-339`。

---

## 二、帧命令字总表

| 命令字 | 名称 | 方向 | 数据区（该帧实际携带） | 说明 |
| --- | --- | --- | --- | --- |
| `0x00` | CMD_HEARTBEAT | PC→设备 | `{}` | 心跳；应答帧 `0x80`，`data` 为 `{"version":"1.0"}` |
| `0x01` | CMD_TTS | PC→设备 | `{"text":"..."}` | TTS 朗读；应答帧 `0x81`，`data` 为 `{"status":"done"}`；参数错 / 引擎不可用回 `code:400/500` |
| `0x02` | CMD_DEVICE_INFO | PC→设备 | `{}` | 设备详细信息；应答帧 `0x82`，`data` 为 12 字段（见「3.3」） |
| `0x03` | CMD_SERIAL_READ | PC→设备 | `{}` | 从串口会话缓冲取增量字节；应答帧 `0x83`，`data` 为 `{"hex":"..","text":"..","bytes":N}`（见「3.4」） |
| `0x04` | CMD_SERIAL_OPEN | PC→设备 | `{"serial":"/dev/ttyS1","baud":9600,"parity":"none","dataBits":8,"stopBits":1}` | 打开串口并起后台读线程；应答帧 `0x84`（见「3.4」） |
| `0x05` | CMD_SERIAL_SEND | PC→设备 | `{"mode":"text","payload":"AT","times":1,"interval":500}` 或 `{"stop":true}` | 单次/循环发送或停止循环；应答帧 `0x85`（见「3.4」） |
| `0x06` | CMD_ACK | 设备→PC | 无（空数据区） | ACK 确认帧，与请求帧同帧序；通知类，不要求 ACK |
| `0x07` | CMD_SERIAL_CLOSE | PC→设备 | `{}` | 停读线程与循环线程、关串口；应答帧 `0x87`（见「3.4」） |
| `0x08` | CMD_SHELL | PC→设备 | `{"command":"ls /sdcard","root":false,"timeout":30}` | 设备端执行 shell 并回传 stdout/stderr/exit；应答帧 `0x88`（见「3.5」） |
| `0x09` | CMD_SCREENSHOT | PC→设备 | `{}` | `screencap` 截屏存设备端，返回文件路径；应答帧 `0x89`（见「3.6」） |
| `0x0A` | CMD_CAMERA | PC→设备 | `{}` 或 `{"cameraId":"0"}` | camera2 无预览拍照存设备端；应答帧 `0x8A`（见「3.7」） |
| `0x0B` | CMD_ACCESSIBILITY_SETTINGS | PC→设备 | `{}` | 检测无障碍服务：未启用时跳转系统设置页；应答帧 `0x8B`，`data` 为 `{enabled,started}`（见「3.8」） |
| `0x0C` | CMD_ACCESSIBILITY_TREE | PC→设备 | `{}` | 返回无障碍服务采集的最顶层应用窗口组件树（v2.16，含弹窗；无可用窗口回退活动窗口）；应答帧 `0x8C`，`data` 为 `{package,nodeCount,truncated,root}`（见「3.9」） |
| `0x0D` | CMD_ACCESSIBILITY_CLICK | PC→设备 | `{"id":"","text":"","desc":""}`（至少一项）+ 可选 `index`/`withinId`/`dryRun`（v2.17） | 按条件匹配节点并执行 ACTION_CLICK（窗口源 v2.16 起为最顶层应用窗口含弹窗，同 `0x0C`；v2.15：id 精确；text/desc 精确或通配符整串匹配，找不到直接 404 不再坐标兜底；不可点击节点回溯可点击祖先；v2.17：`index` 取第 N 个命中（负数倒数）、`withinId` 只在容器子树内匹配、`dryRun` 只定位不点击）；应答帧 `0x8D`，`data` 为 `{clicked,id,text,desc,matchCount,index[,withinId]}`（见「3.10」） |
| `0x0E` | CMD_SCRIPT_UNZIP | PC→设备 | `{"zip":"xxx.zip"}` | 解压 `files/script_in/xxx.zip` 到 `files/script_store/xxx/`；v2.14 起仅认 `script.js`（JS 引擎）；应答帧 `0x8E`，`data` 为 `{script,format:"js",steps,files,path}`（见「3.11」「3.12」） |
| `0x0F` | CMD_SCRIPT_LIST | PC→设备 | `{}` | 列出 `files/script_store/` 下已导入脚本（v2.14 起仅列含 `script.js` 的目录）；应答帧 `0x8F`，`data` 为 `{scripts:[{name,steps,size,importedAt,error?}]}`（见「3.11」） |
| ~~`0x10`~~ | ~~CMD_SCRIPT_RUN~~ | — | — | **v2.14 已退役**：旧 JSON 脚本引擎删除（方案3 §5），JS 脚本统一用 `0x13` 执行；设备端收到回 `unknown cmd: 0x10` |
| `0x13` | CMD_SCRIPT_RUN_JS | PC→设备 | `{"script":"名字","repeat":N}` | Rhino 执行已导入 JS 脚本（方案3，唯一执行入口）；应答帧 `0x93`，`data` 为 `{script,ok,error,summary,logs,truncated}`（见「3.12」） |
| `0x14` | CMD_SCRIPT_STOP | PC→设备 | `{}` | v2.13 新增：停止正在执行的 JS 脚本，幂等；应答帧 `0x94`，`data` 为 `{stopping,wasRunning,forceAbandoned}`（见「3.12」） |
| `0x15` | CMD_TEXT_OP | PC→设备 | `{"op":"clear|selectAll|copy|cut|paste|moveHome|moveEnd|deleteEnter"}` | v2.21 新增：对当前焦点输入框执行无障碍文本操作（找不到焦点输入框回退活动窗口第一个可编辑节点）；应答帧 `0x95`，`data` 为 `{op,applied,textLength,text}`（见「3.13」） |
| `0x80` | CMD_HEARTBEAT_RESPONSE | 设备→PC | 统一信封 | 由 `0x00 \| 0x80` 得到；通知类，不要求 ACK |
| `0x81` | CMD_TTS_RESPONSE | 设备→PC | 统一信封 | 由 `0x01 \| 0x80` 得到；通知类，不要求 ACK |
| `0x82` | CMD_DEVICE_INFO_RESPONSE | 设备→PC | 统一信封 | 由 `0x02 \| 0x80` 得到；通知类，不要求 ACK |
| `0x83` | CMD_SERIAL_READ_RESPONSE | 设备→PC | 统一信封 | 由 `0x03 \| 0x80` 得到；通知类，不要求 ACK |
| `0x84` | CMD_SERIAL_OPEN_RESPONSE | 设备→PC | 统一信封 | 由 `0x04 \| 0x80` 得到；通知类，不要求 ACK |
| `0x85` | CMD_SERIAL_SEND_RESPONSE | 设备→PC | 统一信封 | 由 `0x05 \| 0x80` 得到；通知类，不要求 ACK |
| `0x87` | CMD_SERIAL_CLOSE_RESPONSE | 设备→PC | 统一信封 | 由 `0x07 \| 0x80` 得到；通知类，不要求 ACK |
| `0x88` | CMD_SHELL_RESPONSE | 设备→PC | 统一信封 | 由 `0x08 \| 0x80` 得到；通知类，不要求 ACK |
| `0x89` | CMD_SCREENSHOT_RESPONSE | 设备→PC | 统一信封 | 由 `0x09 \| 0x80` 得到；通知类，不要求 ACK |
| `0x8A` | CMD_CAMERA_RESPONSE | 设备→PC | 统一信封 | 由 `0x0A \| 0x80` 得到；通知类，不要求 ACK |
| `0x8B` | CMD_ACCESSIBILITY_SETTINGS_RESPONSE | 设备→PC | 统一信封 | 由 `0x0B \| 0x80` 得到；通知类，不要求 ACK |
| `0x8C` | CMD_ACCESSIBILITY_TREE_RESPONSE | 设备→PC | 统一信封 | 由 `0x0C \| 0x80` 得到；通知类，不要求 ACK |
| `0x8D` | CMD_ACCESSIBILITY_CLICK_RESPONSE | 设备→PC | 统一信封 | 由 `0x0D \| 0x80` 得到；通知类，不要求 ACK |
| `0x8E` | CMD_SCRIPT_UNZIP_RESPONSE | 设备→PC | 统一信封 | 由 `0x0E \| 0x80` 得到；通知类，不要求 ACK |
| `0x8F` | CMD_SCRIPT_LIST_RESPONSE | 设备→PC | 统一信封 | 由 `0x0F \| 0x80` 得到；通知类，不要求 ACK |
| `0x90` | CMD_SCRIPT_RUN_RESPONSE | 设备→PC | 统一信封 | 由 `0x10 \| 0x80` 得到；**0x10 已于 v2.14 退役，此响应帧不再出现** |
| `0x93` | CMD_SCRIPT_RUN_JS_RESPONSE | 设备→PC | 统一信封 | 由 `0x13 \| 0x80` 得到；通知类，不要求 ACK |
| `0x94` | CMD_SCRIPT_STOP_RESPONSE | 设备→PC | 统一信封 | 由 `0x14 \| 0x80` 得到；通知类，不要求 ACK |
| `0x95` | CMD_TEXT_OP_RESPONSE | 设备→PC | 统一信封 | 由 `0x15 \| 0x80` 得到；通知类，不要求 ACK |
| `0xFF` | CMD_ERROR | 设备→PC | 统一信封 `{"code":400,"message":"unknown cmd: 0x..","data":null}` | 仅未知命令字；业务异常仍走 `cmd \| 0x80` 响应帧（信封内 `code:500`）；通知类，不要求 ACK |

> 表中「统一信封」指 `{"code":200,"message":"success","data":{...}}`，失败为
> `{"code":400/500,"message":"...","data":null}`，由 `ProbeService.java` 的
> `ok()` / `fail()` 生成；各命令字的业务数据在 `data` 内，字段见「三」。

> 设备端不再有旧 `0x03`~`0x05`、`0x07` 业务命令字；`0x03` / `0x04` / `0x05` / `0x07` 现为
> 串口会话四命令字，`0x06` 保留为 ACK，也没有关闭 TCP 连接的命令字；
> 连接由 PC 侧主动关闭，设备端 `ServerSocket` 常驻监听。

`ProbeService.java` 的 `handleFrame()` 计算 `unknown` 与 `respCmd = unknown ? CMD_ERROR : (cmd | 0x80)`。
PC 侧 `pc/probe_test.py` 的 `call()` 用 `r_cmd in (cmd | 0x80, CMD_ERROR)` 通用匹配响应帧，
因此 `0x00` ~ `0x05`、`0x07` ~ `0x0D`、`0x0E` ~ `0x12`、`0x13` ~ `0x14` 的响应帧 `0x80` ~ `0x85`、`0x87` ~ `0x8D`、`0x8E` ~ `0x92`、`0x93` ~ `0x94`
无需为每对命令字单独写匹配分支。

---

## 三、命令字与参数规范

### 3.1 心跳 `CMD_HEARTBEAT (0x00)`

**响应命令字**: `0x80`  
**描述**: 确认设备端探针服务在线，并返回当前程序版本。  
**实现位置**: `ProbeService.java:289-302`（`execute` 的 `CMD_HEARTBEAT` 分支）

#### 请求参数

数据区为 JSON 对象，**无必填字段**，传 `{}` 即可；多余字段被忽略。

```json
{}
```

**请求帧示例**（帧序 `0x09`，长度 2 字节 `02 00`，数据区 `{}`）:

```
AA 55 09 02 00 00 7B 7D 9B 93
```

> 上帧 CRC 为 `9B 93`，按 `ProbeService.java:639-652` 的 `crc16` 与 `pc/probe_test.py:52-71` 的
> `crc16_modbus` + `pack_frame` 实算得出（本地按 CRC16-Modbus 复算一致）。

#### 返回参数

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `code` | int | 成功 `200`；取版本失败 `500` |
| `message` | string | 成功 `success`；失败 `version unavailable` 或 `version unavailable: <异常>` |
| `data` | object \| null | 成功为 `{"version": string}`；失败 `null` |
| `data.version` | string | 程序版本，取自 `AndroidManifest.xml` 的 `android:versionName`（当前 `1.0`），运行时由 `getPackageInfo().versionName` 读取 |

**成功响应**:

```json
{
  "code": 200,
  "message": "success",
  "data": {"version": "1.0"}
}
```

**失败响应**（版本信息不可用时）:

```json
{
  "code": 500,
  "message": "version unavailable",
  "data": null
}
```

**应答顺序**: `ACK (0x06)` → `CMD_HEARTBEAT_RESPONSE (0x80)`，两帧同帧序。

#### 调用方式

按「一、3」的 `pack_frame` / `call` 发送 `cmd = CMD_HEARTBEAT (0x00)`、`obj = {}`；
`pc/probe_test.py:265-273` 有对应断言（校验 `code` / `message` 与 `data.version`）。

### 3.2 TTS 语音朗读 `CMD_TTS (0x01)`

**响应命令字**: `0x81`  
**描述**: 调用设备系统 TTS 引擎朗读文本，朗读完成后返回。  
**实现位置**: `ProbeService.java:303-317`（参数校验）、`ProbeService.java:669-710`（`speak`）、`ProbeService.java:714-754`（`ensureTts` / `await`）

#### 请求参数

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `text` | string | 必填，且 `trim()` 后非空 | 要朗读的文本；缺失或非字符串返回 `400 text must be a string`，空白文本返回 `400 empty text` |

```json
{"text": "设备语音测试"}
```

**请求帧示例**（帧序 `0x0A`，长度 `12 00` = 18 字节）:

```
AA 55 0A 12 00 01 7B 22 74 65 78 74 22 3A 20 22 E4 BD A0 E5 A5 BD 22 7D 9C A8
```

> 上帧数据区为 `{"text": "你好"}`（UTF-8），CRC `9C A8` 按 `ProbeService.java:639-652` /
> `pc/probe_test.py:52-71` 实算得出（本地按 CRC16-Modbus 复算一致）。

#### 返回参数

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `code` | int | 成功 `200`；参数错误 `400`；引擎/朗读失败 `500` |
| `message` | string | 成功 `success`；失败为具体原因 |
| `data` | object \| null | 成功为 `{"status": string}`；失败 `null` |
| `data.status` | string | 朗读成功固定 `done` |

> `speak()` 用 `QUEUE_FLUSH`、`utteranceId = dfm-probe`，由 `UtteranceProgressListener` 的
> `onDone` / `onError` 判定结束（`ProbeService.java:677-706`）。

**成功响应**:

```json
{
  "code": 200,
  "message": "success",
  "data": {"status": "done"}
}
```

**失败响应**（示例：缺少 `text`）:

```json
{
  "code": 400,
  "message": "text must be a string",
  "data": null
}
```

#### TTS 错误码

| `code` | `message` | 触发条件 |
| --- | --- | --- |
| `400` | `text must be a string` | `text` 缺失或不是字符串 |
| `400` | `empty text` | `text` 为空白字符串 |
| `500` | `tts engine unavailable` | 系统 TTS 引擎初始化失败 / 超时（最多等 30 秒） |
| `500` | `tts speak rejected: <code>` | `TextToSpeech.speak()` 返回非 `SUCCESS` |
| `500` | `tts timeout` | 朗读 60 秒未完成 |
| `500` | `tts engine reported error` | 引擎回调报告朗读失败 |
| `500` | `execute failed: <异常>` | `speak()` 抛出未预期异常 |

> TTS 失败**不会断开连接**，服务继续常驻；下次请求可重试。

**应答顺序**: `ACK (0x06)` → `CMD_TTS_RESPONSE (0x81)`，两帧同帧序。
`pc/probe_test.py` 的 `--timeout` 默认 `130.0s`，覆盖引擎初始化 30s + 朗读 60s（`pc/probe_test.py:194-195`）。

#### 调用方式

按「一、3」发送 `cmd = CMD_TTS (0x01)`、`obj = {"text": "设备语音测试"}`；
`pc/probe_test.py:314-339` 覆盖成功应答与缺 `text` / 非字符串 / 空文本三种参数错误。

### 3.3 设备详细信息 `CMD_DEVICE_INFO (0x02)`

**响应命令字**: `0x82`  
**描述**: 设备端 APK 采集本机基础信息、串口节点、摄像头与外设/输入设备，一次回帧返回。  
**实现位置**: `ProbeService.java:318-325`（`execute` 分支）、`ProbeService.java:359-374`（`deviceInfo`）、`ProbeService.java:473-613`（采集方法）

#### 请求参数

数据区为 JSON 对象，**无必填字段**，传 `{}` 即可；多余字段被忽略。

```json
{}
```

**请求帧示例**（帧序 `0x0B`，长度 `02 00`，数据区 `{}`）:

```
AA 55 0B 02 00 02 7B 7D 3B B1
```

#### 返回参数

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `code` | int | 成功 `200`；采集整体失败 `500 device info failed: <异常>` |
| `message` | string | 成功 `success`；失败为具体原因 |
| `data` | object \| null | 成功为设备详细信息对象；失败 `null` |
| `data.androidVersion` | string | 安卓版本（`Build.VERSION.RELEASE`，如 `11`） |
| `data.sdk` | int | SDK 版本号（`Build.VERSION.SDK_INT`） |
| `data.model` | string | 机型（`Build.MODEL`） |
| `data.manufacturer` | string | 厂商（`Build.MANUFACTURER`） |
| `data.device` | string | 设备代号（`Build.DEVICE`） |
| `data.displayVersion` | string | 构建显示版本（`Build.DISPLAY`） |
| `data.sn` | string | 序列号（`getprop ro.serialno`），不可读时为 `Unknown` |
| `data.buildDate` | string | 构建日期（`getprop ro.build.date`），不可读时为 `Unknown` |
| `data.kernelVersion` | string | `/proc/version` 首行，不可读时为 `Unknown` |
| `data.serialPorts` | array\<string\> | `/dev` 下 `ttyS*` / `ttyUSB*` / `ttyACM*` 串口节点路径，排序后返回；不可读时为空数组 |
| `data.cameras` | array\<object\> | `CameraManager` 枚举的摄像头，见下表；不可用时为空数组 |
| `data.peripherals` | array\<object\> | `InputManager` 输入设备 + `UsbManager` USB 设备，见下表；不可用时为空数组 |

**`data.cameras[]` 元素**:

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `id` | string | 摄像头 id（如 `0`、`1`） |
| `facing` | string | `front` / `back` / `external` / `unknown`（取 `LENS_FACING` 失败时降级 `unknown`） |
| `resolution` | string | `WxH`（`SENSOR_INFO_PIXEL_ARRAY_SIZE`）或 `unknown` |

**`data.peripherals[]` 元素**:

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `type` | string | `input`（输入设备）或 `usb`（USB 设备） |
| `id` | int | 设备 id |
| `name` | string | 设备名称，取不到时 `unknown` / `getDeviceName()` |
| `vendorId` | int | 仅 `type:usb`：厂商 id |
| `productId` | int | 仅 `type:usb`：产品 id |

**成功响应**（结构示意，列表内容随真机变化）:

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "androidVersion": "11",
    "sdk": 30,
    "model": "rk3568_r",
    "manufacturer": "rockchip",
    "device": "rk3568_r",
    "displayVersion": "rk3568_r-userdebug 11 ...",
    "sn": "202600298120",
    "buildDate": "Tue Sep 29 11:12:30 CST 2026",
    "kernelVersion": "Linux version 4.19.232 ...",
    "serialPorts": ["/dev/ttyS0", "/dev/ttyS1"],
    "cameras": [{"id": "0", "facing": "back", "resolution": "1920x1080"}],
    "peripherals": [{"type": "input", "id": 1, "name": "touchscreen"}]
  }
}
```

**失败响应**（采集整体抛异常时）:

```json
{
  "code": 500,
  "message": "device info failed: <异常>",
  "data": null
}
```

> 单项采集失败**不会**使整帧失败：`getprop` / `kernelVersion` 各自降级 `Unknown`，
> 串口 / 摄像头 / 外设列表各自 `catch` 后降级为空数组或含 `unknown` 字段的项，
> 互不影响。列表长度取决于真机系统是否允许读取对应节点/服务。

**应答顺序**: `ACK (0x06)` → `CMD_DEVICE_INFO_RESPONSE (0x82)`，两帧同帧序。

#### 调用方式

按「一、3」发送 `cmd = CMD_DEVICE_INFO (0x02)`、`obj = {}`；
`pc/probe_test.py:275-286` 有 12 个字段的存在性断言。

### 3.4 串口会话 `0x04` / `0x03` / `0x05` / `0x07`

按 `串口助手-反编译说明.md` 的透传逻辑：设备端**不做帧头、长度、校验、粘包/半包重组**，
`read()` 返回多少原样回调多少，发送侧把输入原样写出；Hex/Txt 由页面选择展示。
设备端只保持**一个**服务级会话，所有串口方法 `synchronized` 串行化。

- **实现位置**: `ProbeService.java` 的 `serialOpen()` / `serialRead()` / `serialSend()` /
  `serialClose()` / `shutdownSerialSession()` / `stopSerialLoop()` / `appendSerialBytes()` /
  `buildSttyCommand()` / `hexToBytes()` / `toHex()` / `isValidBaud()`，以及 `SerialSession` /
  `SerialReadTask` / `SerialSendTask` 内部类。
- **依赖**: 需设备已 root 且串口节点可读写；设备端直接 open 节点，不经 `adb shell`。

#### 3.4.1 `0x04 CMD_SERIAL_OPEN` 打开会话

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `serial` | string | 是 | 串口设备节点，如 `/dev/ttyS3`；空、含空白或节点不存在回 `400` |
| `baud` | int | 是 | 13 个支持值：`1200` `2400` `4800` `9600` `19200` `38400` `57600` `115200` `230400` `460800` `921600` `1500000` `3000000`；其余回 `400 baud must be one of: ...` |
| `parity` | string | 否 | `none` / `odd` / `even`，默认 `none`，其余回 `400 parity must be none / odd / even` |
| `dataBits` | int | 否 | `5` / `6` / `7` / `8`，默认 `8`，其余回 `400 dataBits must be 5 / 6 / 7 / 8` |
| `stopBits` | int | 否 | `1` / `2`，默认 `1`，其余回 `400 stopBits must be 1 / 2` |

`stty` 命令由 `buildSttyCommand()` 生成：
`stty -F <serial> <baud> cs<N> [-]parenb [parodd] [-]cstopb raw -echo`
（`parity=none` → `-parenb`、`odd` → `parenb parodd`、`even` → `parenb -parodd`；
`stopBits=2` → `cstopb`，否则 `-cstopb`）。`stty` 非 0 退出回 `500 stty failed (exit N): ...`。

成功后 `RandomAccessFile(serial,"rw")` 打开节点，起后台读线程持续 `read()`（每轮 ≤512B、
无数据 sleep 10ms）写入会话缓冲；重复 OPEN 先关旧会话。返回
`{"serial","baud","parity","dataBits","stopBits","stty"}`。

#### 3.4.2 `0x03 CMD_SERIAL_READ` 取增量

不带参数。从会话读缓冲**取全部增量并清空**，返回：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `hex` | string | 空格分隔大写 hex（如 `"01 02 03"`），无数据为空串 |
| `text` | string | 同一批字节的 UTF-8 解码文本（原样，不做转义或帧解析） |
| `bytes` | int | 本轮取出的字节数 |

缓冲上限 `MAX_SERIAL_BUFFER = 65536`，溢出丢最旧字节。未 OPEN 回
`400 serial session not opened`；读线程已退出回 `400 serial read thread stopped`。
PC 轮询此命令字即实现「打开串口持续读」；**应答顺序** `ACK (0x06)` → `0x83`，两帧同帧序。

#### 3.4.3 `0x05 CMD_SERIAL_SEND` 发送

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `mode` | string | 否 | `text`（默认）/ `hex`，其余回 `400 mode must be text / hex` |
| `payload` | string | 是 | 发送内容；空回 `400 payload is required`；`hex` 模式每 2 字符转 1 字节，奇数位 / 非法字符 / 空串回 `400` |
| `times` | int | 否 | 默认 `1`；`0` 表示持续到手动停止，`0..10000`，越界回 `400 times must be 0..10000 (0 = until stopped)` |
| `interval` | int | 否 | 循环间隔毫秒，默认 `500`，`0..60000`，越界回 `400 interval must be 0..60000ms` |
| `stop` | bool | 否 | `true` 时只停止循环发送（幂等），返回 `{"stopped":bool}` |

`times == 1` 时同步 `raf.write(bytes)`；否则起设备端后台线程按 `interval` 定时写出，
**立即回响应**（不等待循环结束）。参数校验在会话状态检查之前，未 OPEN 时参数错误仍回 `400`
参数信息，参数合法但未 OPEN 回 `400 serial session not opened`。
返回 `{"mode","bytes","times","interval","loop"}`（`loop` 表示是否起后台循环）。

#### 3.4.4 `0x07 CMD_SERIAL_CLOSE` 关闭会话

不带参数。置 `reading=false`、停循环线程并 interrupt、`raf.close()`、清缓冲，返回
`{"closed":bool}`（是否确有会话）。服务 `onDestroy` 也会调用 `shutdownSerialSession()`。
**应答顺序** `ACK (0x06)` → `0x87`。

#### 调用方式

按「一、3」依次发送 `0x04`（带 5 参数）→ 轮询 `0x03`（`{}`）→ `0x05`
（`{"mode":"text","payload":"AT"}`）→ `0x07`（`{}`）；
`pc/probe_test.py` 的 `[6/8]` 段覆盖四命令字共 16 个参数校验用例（未 OPEN 读取/发送、
五个 OPEN 参数、`0x05` 载荷与次数/间隔、`0x07` 与 `stop` 幂等），不打开真机串口。

**以下内容为旧版一次性读取（`duration` / `maxBytes`）的真机历史记录**，新 v2.4 协议设备端
已改为会话式、不再返回 `duration`、不做帧解析；`3.4` 的新语义以上文为准。
业务层若仍需按刷卡模块帧格式切帧，由调用方在 PC 侧自行处理。

**真机实测返回（历史记录）**（设备 `202600298120`，已 root，`/dev/ttyS1` -> `/dev/ttyDC1`，刷卡模块 UART 接 `/dev/ttyS1`、`9600`）：

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "hex": "02 09 01 50 7A EE 66 AA 03 02 09 01 50 7A EE 66 AA 03",
    "bytes": 18,
    "duration": 4563
  }
}
```

> 设备未 root 或节点不可读写时，`stty` 配置失败 / `open` 被拒通常回
> `500 serial read failed`（`ProbeService.java:402-413`）。

#### 读取结果的帧格式（业务层，非帧协议）

`data.hex` 是串口原始字节，帧协议层不做解析。所接刷卡模块（依据用户提供的
《电子班牌刷卡二次开发接口.doc》）在 `9600` 下输出固定 9 字节帧：

| 字节 | 值 | 说明 |
| --- | --- | --- |
| 1 | `0x02` | 数据头（固定） |
| 2 | `0x09` | 整帧长度 9 字节（含头尾） |
| 3 | `0x01` / `0x02` | 卡片类型：`0x01` MIFARE 1K、`0x02` EM4100 |
| 4~7 | SN0~SN3 | 4 字节卡号 |
| 8 | BCC | 第 2~7 字节逐字节异或 |
| 9 | `0x03` | 数据结尾（固定） |

- 模块文档示例 `02 09 02 04 2E 53 82 F0 03`：卡类型 `0x02` EM4100、卡号 `04 2E 53 82`、
  BCC = `09 ^ 02 ^ 04 ^ 2E ^ 53 ^ 82 = F0`。
- 真机实测 `02 09 01 50 7A EE 66 AA 03`：卡类型 `0x01` MIFARE 1K、卡号 `50 7A EE 66`、
  BCC = `09 ^ 01 ^ 50 ^ 7A ^ EE ^ 66 = AA`，校验通过。
- 一次刷卡可能输出多帧相同数据（实测 `bytes: 18` = 2 帧），需按 `0x02`...`0x03` 切帧去重。
- 实测出现过短帧 `02 09 01 61 12 C6 AE 03`（`bytes: 8`，缺 BCC `13`），
  属读取窗口内未收满整帧；解析前须按帧头 / 长度 / 帧尾 + BCC 校验，不完整帧丢弃或重读。
- `data.duration` 为设备端实际耗时，实测 `6862` / `4563` 均大于请求 `duration: 2000`
  （原因待查）；是否读到数据以 `bytes` / `hex` 为准，不要用 `duration` 判断。

### 3.5 Shell 命令执行 `CMD_SHELL (0x08)`

**响应命令字**: `0x88`  
**描述**: PC 下发 shell 命令，设备端执行并回传 stdout / stderr / 退出码。  
**实现位置**: `ProbeService.java:417-435`（`execute` 分发）、`ProbeService.java:715-775`（`shellExec`）、`ProbeService.java:777-790`（`drainStream` 截断读取）

#### 请求参数

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `command` | string | 必填，且 `trim()` 后非空 | 要执行的 shell 命令；缺失或空白返回 `400 command is required` |
| `root` | bool | 可选，默认 `false` | `true` 时经 `su 0 sh -c <command>` 以 root 执行（需设备已 root）；`false` 用 `sh -c <command>` 以应用身份执行 |
| `timeout` | int | 可选，默认 `30`，范围 `1..120`（秒） | 超时强杀进程，越界返回 `400 timeout must be 1..120 seconds`；超时未退出时 `exit` 返回 `-1` |

```json
{"command": "ls /sdcard", "root": false, "timeout": 30}
```

#### 返回参数

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `data.stdout` | string | 标准输出，按字节截断至上限 10000 字节 |
| `data.stderr` | string | 标准错误，按字节截断至上限 10000 字节 |
| `data.exit` | int | 进程退出码；`-1` 表示超时被强杀 |
| `data.truncated` | bool | stdout 或 stderr 是否发生截断 |

**成功响应**:

```json
{
  "code": 200,
  "message": "success",
  "data": {"stdout": "...\n", "stderr": "", "exit": 0, "truncated": false}
}
```

**应答顺序**: `ACK (0x06)` → `CMD_SHELL_RESPONSE (0x88)`，两帧同帧序。

#### 调用方式

`DFM-service` 端 `POST /api/probe/message` 传 `{"deviceId":"...","cmd":8,"data":{...}}`；
前端「探针工具 → Shell 命令执行」卡片。

#### 注意

- 以应用身份执行时受 Android 应用沙箱限制（无 `pm`、`dumpsys` 等特权命令），需要特权命令请勾选 root。
- 本设备 su 不支持 `-c`，root 模式固定用 `su 0 sh -c <command>` 形式，勿改为 `su -c`。
- stdout / stderr 各截断至 10000 字节并置 `truncated: true`；响应 JSON 超过单帧 65535 字节时
  由 `handleFrame` 兜底回 `500 response too large: N`（见「四」）。

### 3.6 屏幕截图 `CMD_SCREENSHOT (0x09)`

**响应命令字**: `0x89`  
**描述**: 调用设备端 `screencap -p` 截屏，PNG 存应用外部私有目录并返回路径与大小。  
**实现位置**: `ProbeService.java:792-812`（`takeScreenshot`）、`ProbeService.java:814-848`（`runCapture`）、`ProbeService.java:1032-1042`（`ensureFilesDir`）

#### 请求参数

数据区为 JSON 对象，**无必填字段**，传 `{}` 即可。

#### 执行策略

1. 先以应用身份执行 `screencap -p <path>`；
2. 失败（退出码非 0 或文件为空）自动回退 `su` 兜底（v2.20）：root 截到 `/dev/dfm_shot.png`
   并 `chmod 644`，再由 root 拷进应用外部目录 `shot_su_*.png` 并 `chmod 666` 后改名。
   兼容只支持 `su <uid> <cmd>` 形式的固件（不支持 `-c`），且应用可直接读产物；
3. 两条路径均失败回 `500 screencap failed (direct and su)`，并清理残留空文件。
4. **PC 端兑底（v2.20，服务端 `probe.py`）**：`/api/probe/capture` 收到 `0x09` 失败应答时，
   自动改用 PC 端 `adb exec-out screencap -p` 重截（adb `shell` 域不受 `untrusted_app`
   SELinux 限制）；成功则应答 `data` 改为 `{path:"adb-screencap.png", size, via:"adb", base64}`
   ——PNG base64 直接放进应答，前端无需再按 path 读文件；仍失败才透传原错误。

#### 返回参数

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `data.path` | string | PNG 绝对路径，形如 `/sdcard/Android/data/com.dfm.probe/files/shot_yyyyMMdd_HHmmss.png` |
| `data.size` | int | 文件字节数 |
| `data.via` | string | `direct`（应用身份直连成功）/`su`（回退 root 成功）；走 PC 端兑底时为 `adb`，且 `data` 含 `base64` 字段（无设备端文件） |

**成功响应**:

```json
{
  "code": 200,
  "message": "success",
  "data": {"path": "/sdcard/Android/data/com.dfm.probe/files/shot_20261115_163000.png", "size": 359247, "via": "su"}
}
```

**应答顺序**: `ACK (0x06)` → `CMD_SCREENSHOT_RESPONSE (0x89)`，两帧同帧序。

#### 调用方式

`DFM-service` 端 `POST /api/probe/capture` 传 `{"deviceId":"...","kind":"screenshot"}`；
前端「探针工具 → 屏幕截图」卡片，截图成功后由前端调 `/api/device/files/base64` 拉回预览。

### 3.7 摄像头拍照 `CMD_CAMERA (0x0A)`

**响应命令字**: `0x8A`  
**描述**: camera2 API 无预览拍照（JPEG，画质 95），照片存应用外部私有目录并返回路径与尺寸。  
**实现位置**: `ProbeService.java:857-1006`（`takePhoto`）、`ProbeService.java:1008-1030`（`pickCamera`）、`ProbeService.java:1032-1042`（`ensureFilesDir`）；权限声明 `AndroidManifest.xml` 的 `uses-permission android.permission.CAMERA`

#### 前置条件

- `AndroidManifest.xml` 已声明 `CAMERA` 权限；**运行时授权由 PC 端完成**：
  `adb shell pm grant com.dfm.probe android.permission.CAMERA`（probe 不弹授权框）。
  权限未授予时返回 `500 camera permission not granted (PC: pm grant ...)`。
- `DFM-service` 的 `POST /api/probe/capture`（`kind=photo`）已自动执行 `pm grant` 后再发帧。
- **Android 11 while-in-use 限制**：probe 的前台服务从后台 START 广播拉起，系统不授予
  CAMERA capability，直接 openCamera 会被 CameraService 拒为
  `CAMERA_DISABLED "disabled by policy"`（appops `allow` 也无法绕过，该检查不走 AppOps）。
  解决：PC 端先 `adb shell am start -n com.dfm.probe/.GhostActivity` 拉起透明辅助 Activity
  （不拦截触摸、不抢焦点、覆盖锁屏、停留 15 秒自动 finish），进程短暂回到 TOP 获得
  CAMERA capability 后（建议间隔 ≥1 秒）再发 `0x0A`；超窗后重试会再次被拒。
  旧版 APK 无此 Activity，`am start` 报 `Error: Activity class ... does not exist`，行为同旧版。

#### 请求参数

| 字段 | 类型 | 约束 | 说明 |
| --- | --- | --- | --- |
| `cameraId` | string | 可选 | 指定摄像头 ID（可用 `0x02` 设备详细信息返回的 `cameras` 列表查询）；必须存在，否则 `400 camera not found: <id>`。缺省时默认取后置（`LENS_FACING_BACK`），无后置取第一个；设备无摄像头返回 `500 no camera on device` |

```json
{"cameraId": "0"}
```

#### 返回参数

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `data.path` | string | JPEG 绝对路径，形如 `/sdcard/Android/data/com.dfm.probe/files/photo_yyyyMMdd_HHmmss.jpg` |
| `data.size` | int | 文件字节数 |
| `data.cameraId` | string | 实际使用的摄像头 ID |
| `data.width` | int | 图片宽（像素，取该摄像头支持的最大 JPEG 分辨率） |
| `data.height` | int | 图片高（像素） |

**成功响应**:

```json
{
  "code": 200,
  "message": "success",
  "data": {"path": "/sdcard/Android/data/com.dfm.probe/files/photo_20261115_163000.jpg", "size": 184320, "cameraId": "0", "width": 1920, "height": 1080}
}
```

**失败响应**（权限未授予）:

```json
{
  "code": 500,
  "message": "camera permission not granted (PC: pm grant com.dfm.probe android.permission.CAMERA)",
  "data": null
}
```

**应答顺序**: `ACK (0x06)` → `CMD_CAMERA_RESPONSE (0x8A)`，两帧同帧序。

#### 超时与并发

- 打开摄像头 5 秒、配置会话 5 秒、等待成像 15 秒，超时分别返回
  `500 camera open timeout` / `500 capture session timeout` / `500 capture timeout`。
- 同一摄像头被其他进程占用时 `openCamera` 报错回 `500 cmd failed: ...`。
- 拍照全程独占摄像头，结束即释放（`session.close` / `device.close` / `reader.close`）。

#### 调用方式

- 摄像头列表：`DFM-service` 端 `POST /api/probe/cameras` 传 `{"deviceId":"..."}`，内部复用 `0x02`
  设备详细信息帧，返回 `data.cameras`（`[{id, facing, resolution}]`）；无摄像头时为空数组。
  前端「探针工具 → 摄像头拍照」先调它，多于一个摄像头时弹窗选择，再把选中的 `cameraId` 传给拍照。
- 拍照：`DFM-service` 端 `POST /api/probe/capture` 传
  `{"deviceId":"...","kind":"photo","cameraId":"0"}`；服务端把照片读成 base64 放进
  `data.response.data.base64`，随后立即 `adb shell rm -f <path>` **删除设备端照片**
  （`deleted` 为删除结果；读图失败仍删除，并以 `readError` 说明原因）。
  前端直接用该 base64 预览，不再调 `/api/device/files/base64`。
- 截图：`kind=screenshot` 行为不变，响应只带 `data.response.data.path`，由前端调
  `/api/device/files/base64` 读取预览，设备端截图文件保留。

### 3.8 无障碍设置页跳转 `CMD_ACCESSIBILITY_SETTINGS (0x0B)`

**响应命令字**: `0x8B`  
**描述**: 检测「DFM Probe」无障碍服务（`DfmAccessibilityService`）是否已启用：未启用时跳转系统「无障碍」设置页，由用户手动启用；已启用时不跳页、直接返回。probe 是无界面应用，无障碍权限无法自行授予或静默授予，此命令字只在缺权限时把设置页拉到前台。  
**实现位置**: `ProbeService.java` 的 `openAccessibilitySettings()`；服务注册 `AndroidManifest.xml` 的 `DfmAccessibilityService`（`BIND_ACCESSIBILITY_SERVICE`）与 `res/xml/accessibility_service_config.xml`

#### 前置条件

- 无。任何场景下均可发送；服务已启用时设备端不做任何跳转，仅返回状态。

#### 请求参数

无字段，数据区传空对象 `{}`。

#### 返回参数

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `data.enabled` | bool | 「DFM Probe」无障碍服务是否已启用 |
| `data.started` | bool | 是否执行了跳转：`enabled=false` 时为 `true`（已打开设置页），`enabled=true` 时为 `false`（不跳页）；`startActivity` 抛异常时走统一 `500 cmd failed: <异常>` |

**成功响应**（未启用，已跳转设置页）:

```json
{
  "code": 200,
  "message": "success",
  "data": {"enabled": false, "started": true}
}
```

**成功响应**（已启用，未跳转）:

```json
{
  "code": 200,
  "message": "success",
  "data": {"enabled": true, "started": false}
}
```

**应答顺序**: `ACK (0x06)` → `CMD_ACCESSIBILITY_SETTINGS_RESPONSE (0x8B)`，两帧同帧序。

#### 调用方式

`DFM-service` 端 `POST /api/probe/message` 传 `{"deviceId":"...","cmd":11,"data":{}}`；
前端「探针工具 → 无障碍设置页」按钮：设备端未启用时打开设置页（在设备「已下载的服务/应用」里启用「DFM Probe」），
已启用时直接提示权限已开启、不跳页。

### 3.9 无障碍组件树 `CMD_ACCESSIBILITY_TREE (0x0C)`

**响应命令字**: `0x8C`  
**描述**: 返回无障碍服务采集的**当前屏幕最顶层应用窗口**组件树（v2.16 起：遍历 `getWindows()`
取最上层 `TYPE_APPLICATION` 窗口根节点递归序列化；无可用窗口时回退 `rootInActiveWindow`），
用于 UI 结构分析。此前用 `rootInActiveWindow` 只能拿到焦点活动窗口，弹窗型独立窗口
（对话框 Activity、系统弹窗等）盖在主窗口上时焦点仍留在主窗口，导致弹窗内容抓不到。  
**实现位置**: `ProbeService.java` 的 `accessibilityTree()` / `serializeNode()`、
`DfmAccessibilityService.java`（`sInstance` 静态持有、`topWindowRoot()`）；配置
`res/xml/accessibility_service_config.xml`（`canRetrieveWindowContent=true`、
`flagRetrieveInteractiveWindows`）

#### 前置条件

- 设备端已启用「DFM Probe」无障碍服务。未启用时**保底自动拉起系统无障碍设置页**（同 `0x0B` 行为），
  并返回 `500 accessibility service not enabled (已在设备上打开无障碍设置页，请启用 DFM Probe 后重试)`。
- 设备当前有可采集的活动窗口；无窗口（如锁屏、桌面切换瞬间）返回 `500 no active window for accessibility`。

#### 请求参数

无字段，数据区传空对象 `{}`。

#### 返回参数

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `data.package` | string | 当前窗口所属应用包名 |
| `data.nodeCount` | int | 实际写入响应的节点数（含上限内的全部节点） |
| `data.truncated` | bool | 节点数达到 150 上限被截断时为 `true`，此时树不完整 |
| `data.root` | object | 根节点，字段见下 |

节点对象字段（递归结构，`children` 为子节点数组）：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `class` | string | 节点类名，如 `android.widget.Button` |
| `text` | string | 文本内容，无则空串 |
| `desc` | string | contentDescription，无则空串 |
| `id` | string | viewIdResourceName（如 `com.xxx:id/btn_ok`），无则空串 |
| `bounds` | string | 屏幕坐标 `l,t,r,b` |
| `clickable` / `scrollable` / `enabled` | bool | 交互属性 |
| `children` | array | 子节点数组（被截断丢弃的子树不出现） |

**成功响应**:

```json
{
  "code": 200,
  "message": "success",
  "data": {"package": "com.example.app", "nodeCount": 86, "truncated": false, "root": {"class": "android.widget.FrameLayout", "text": "", "desc": "", "id": "", "bounds": "0,0,1080,2340", "clickable": false, "scrollable": false, "enabled": true, "children": []}}
}
```

**失败响应**（服务未启用，设备端已自动拉起无障碍设置页）:

```json
{
  "code": 500,
  "message": "accessibility service not enabled (已在设备上打开无障碍设置页，请启用 DFM Probe 后重试)",
  "data": null
}
```

**应答顺序**: `ACK (0x06)` → `CMD_ACCESSIBILITY_TREE_RESPONSE (0x8C)`，两帧同帧序。

#### 边界与并发

- 节点数上限 150（`ProbeService.java` 的 `MAX_TREE_NODES`）：达到上限停止展开，超限子树整棵丢弃（不在 `children` 出现），`truncated` 置 `true`——防止深层树把响应撑破单帧 65535 字节上限。
- 响应整帧仍超 65535 时由帧层兜底改写 `500 response too large: N`（见「四」）。
- 采集在命令处理线程内同步执行，遍历期间无障碍事件可能并发更新节点树，`AccessibilityNodeInfo` 读取本身线程安全，极端情况下个别节点可能返回过期 bounds；重新发一帧即可取到最新树。

#### 调用方式

`DFM-service` 端 `POST /api/probe/message` 传 `{"deviceId":"...","cmd":12,"data":{}}`；
前端「探针工具 → 无障碍组件树」按钮，树按层级缩进显示在结果区（包名 / 节点数 / 截断标记头行 + 逐节点文本）。

### 3.10 无障碍点击 `CMD_ACCESSIBILITY_CLICK (0x0D)`

**响应命令字**: `0x8D`  
**描述**: 设备端在无障碍组件树中按条件匹配节点，直接对该节点（或其最近可点击祖先）执行
`AccessibilityNodeInfo.ACTION_CLICK`——真无障碍点击，不走坐标注入，可命中不可见/被遮挡控件；
节点不支持 `ACTION_CLICK`（如纯展示控件，自身与祖先链均不可点击）时，经无障碍服务
`dispatchGesture` 在节点 bounds 中心坐标派发 1ms 点击手势兜底（API 24+，无需 root）。  
**实现位置**: `ProbeService.java` 的 `accessibilityClick()` / `collectClickableMatches()`（v2.17 收集式匹配，替代旧 `findClickableNode()` 首中即返）/ `resolveClickable()` / `findNodeById()` / `nodeMatches()`；坐标兜底在 `DfmAccessibilityService.dispatchTap()`  
**窗口源（v2.16）**: 同 `0x0C`，匹配范围从「焦点活动窗口」改为「最顶层应用窗口」（`topWindowRoot()`），弹窗内的按钮/节点现在可直接命中。

#### 前置条件

- 设备端已启用「DFM Probe」无障碍服务。未启用时**保底自动拉起系统无障碍设置页**（同 `0x0C` 行为），
  并返回 `500 accessibility service not enabled (已在设备上打开无障碍设置页，请启用 DFM Probe 后重试)`。
- 设备当前有可采集的活动窗口；无窗口返回 `500 no active window for accessibility`。

#### 请求参数

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `id` | string | 否 | viewIdResourceName **精确相等**，如 `com.xxx:id/btn_ok` |
| `text` | string | 否 | 节点文本：无通配符时**精确相等**；支持通配符（见下） |
| `desc` | string | 否 | contentDescription：规则同 `text` |
| `index` | int | 否 | **v2.17** 命中序号：同条件命中多个节点时取第 N 个；`0`=文档序第一个（缺省，与旧行为一致）、负数倒数（`-1`=最后一个）。越界回 `404` 并附命中数与有效范围。**v2.18** 脚本链路（PC 执行/设备端 JS）支持整数字符串与关键字文本（如 `{执行次数}`），展开后仍为数字；直发本帧必须传数字 |
| `withinId` | string | 否 | **v2.17** 容器 resource-id（精确相等）：先按此 id 定位容器节点，再只在容器子树（含容器自身）内按 `id/text/desc` 匹配；容器不存在回 `404 withinId 容器未找到`。用于弹窗/列表容器内重名控件的范围限定。最长 200 字符 |
| `dryRun` | bool | 否 | **v2.17** 调试参数：只匹配定位不点击，返回 `matchCount` 与目标 `targetBounds`（歧义检测/脚本调试用） |

`id/text/desc` 至少填一项；多项同时填写时为 AND 关系（全部满足才命中）。每项最长 200 字符。

#### 匹配规则（v2.15）

- **text / desc 通配符**（id 无通配符，始终精确相等）：

  | 符号 | 含义 | 示例 |
  | --- | --- | --- |
  | `*` | 匹配任意数量任意字符 | `其*设置` 命中「其他设置」「其他高级设置」 |
  | `?` | 匹配单个任意字符 | `其?设置` 命中「其他设置」 |
  | `[abc]` | 匹配方括号内任一字符（支持区间 `[a-z]`、`[!a]` 取反） | `[网安]络和互联网` 命中「网络和互联网」 |
  | `{a,b}` | 匹配花括号内任一选项（选项可含通配符） | `{确定,确认}` 命中「确定」或「确认」 |

  - 不含任何通配符时为**精确相等**（v2.14 及以前是包含匹配，会导致「设置」误点「其他设置」，已改）；
  - 含通配符时为**整串匹配**（pattern 须覆盖整个 value，非子串）：`*互联网*` 能命中「网络和互联网」，
    但 `互联网` 单独不能（不再是包含匹配）；
  - 通配符规则与脚本步骤输入框旁提示一致（前端 title 提示）。
- 深度优先遍历当前窗口组件树（节点数上限 150，同 `0x0C`），收集**全部**满足已填条件的节点
  （v2.17 收集式匹配；去重后按文档序排列）。`matchCount` 为命中总数：
  - 不填 `index`（或 `index=0`）点击第 1 个——与 v2.15「首中即点」行为完全一致，老脚本零影响；
  - `index=N` 点击第 N+1 个，`index=-N` 点击倒数第 N 个；命中 0 个或越界回 `404`
    （消息附命中数与有效范围，如「命中 12 个节点，index=99 超出范围（有效 -12 ~ 11）」）；
  - 应答 `data.matchCount` 可用于**歧义检测**：`matchCount > 1` 说明条件不唯一，可改用更精确
    条件/`withinId` 限定，或用 `index` 逐个定点。
- `withinId` 范围限定（v2.17）：先按 `withinId` 精确查找容器节点（找不到回 `404`），之后
  `id/text/desc` 匹配与 `index` 计数都只在容器子树内进行。典型用法：弹窗与主界面都有「取消」
  按钮时，`{"text":"取消","withinId":"…:id/dialogRoot"}` 只点弹窗里的那个。
- 命中节点自身 `clickable=false` 时，向上回溯取**最近的可点击祖先**执行点击（文本节点常包在父容器按钮内）。
- 自身与祖先链均不可点击时**仍返回该命中节点**：先尝试 `ACTION_CLICK`（预期失败），随后经
  `dispatchGesture` 在节点 bounds 中心派发 1ms 点击手势兜底（API 24+，无需 root）。
- 节点完全不在树中（或已填条件全部不满足）返回 `404 无障碍树未找到节点（…）`；
  **v2.15 起无任何坐标兜底**：PC 端脚本 `accClick` 步骤不再做「desc-only/text-only/id-only 多轮降级」
  与「录制坐标 input tap 兜底」（旧行为会在页面变化时误点无关节点），404 即步骤失败，可配合
  `condition accExists` 先判存在再点击，或改用通配符放宽匹配。

#### 返回参数

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `data.clicked` | bool | 是否完成点击（`ACTION_CLICK` 成功或手势兜底成功均为 `true`；失败直接回错误信封） |
| `data.id` / `data.text` / `data.desc` | string | 原样回显本次匹配条件 |
| `data.matchCount` | int | **v2.17** 本次条件命中（去重后）的节点总数 |
| `data.index` | int | **v2.17** 原样回显命中的序号（缺省 `0`） |
| `data.withinId` | string | **v2.17** 请求填了容器 id 时原样回显 |

**成功响应**:

```json
{
  "code": 200,
  "message": "success",
  "data": {"clicked": true, "id": "com.example.app:id/btn_ok", "text": "", "desc": "", "matchCount": 3, "index": 0}
}
```

**v2.17 dryRun 响应**（不点击，仅定位）:

```json
{
  "code": 200,
  "message": "success",
  "data": {"dryRun": true, "id": "com.example.app:id/add", "text": "", "desc": "", "matchCount": 12, "index": 2, "targetBounds": "970,376,1415,609"}
}
```

**失败响应**（条件未命中 / 手势派发失败 / 服务未启用）:

```json
{"code": 404, "message": "无障碍树未找到节点（id=com.example.app:id/btn_ok）；请确认目标界面在前台", "data": null}
{"code": 404, "message": "命中 12 个节点，index=99 超出范围（有效 -12 ~ 11）", "data": null}
{"code": 404, "message": "withinId 容器未找到（id=com.example.app:id/dialogRoot）；请确认容器 resource-id 正确且界面在前台", "data": null}
{"code": 500, "message": "节点不支持 ACTION_CLICK 且手势派发失败（clickable=false, dispatchGesture=false）", "data": null}
{"code": 500, "message": "accessibility service not enabled (已在设备上打开无障碍设置页，请启用 DFM Probe 后重试)", "data": null}
```

**应答顺序**: `ACK (0x06)` → `CMD_ACCESSIBILITY_CLICK_RESPONSE (0x8D)`，两帧同帧序。

#### 调用方式

`DFM-service` 端模拟脚本「无障碍点击（accClick）」步骤自动调用（`routes/script.py` 走
`POST /api/probe/message` 传 `cmd:13`）；探针工具页可手工发 `{"deviceId":"...","cmd":13,"data":{"text":"登录"}}` 验证。
脚本步骤与「判断」条件（accClick/accExists）均支持 `withinId`（容器）与 `index`（命中序号）配置项
（前端 TabScript.vue 配置行「容器ID」「命中序号」；v2.18 起命中序号为文本输入，支持整数、
整数字符串或 `{执行次数}` 等关键字，非法值回退 `0`）；设备端 JS 引擎宿主函数
`accClick({id,text,desc,withinId,index})` · `textOp("clear|selectAll|copy|cut|paste|moveHome|moveEnd|deleteEnter")` · `insertText("cursor|home|end", 文本)`（均 v2.21） 同步支持（`accExists` 支持 `withinId`；v2.18 起
`index` 亦支持关键字文本，运行期展开），执行结果含 `matchCount` 可供 `dfm.log` 输出歧义提示。

### 3.11 设备端脚本包 `0x0E` / `0x0F`（v2.14：仅 JS 引擎，旧 JSON 引擎已退役）

> **v2.14 变更**（方案3，见 `docx/脚本方案3-设备端JS执行设计.md` §5）：旧 JSON 脚本
> 引擎（`ScriptEngine.java`）与 `0x10 CMD_SCRIPT_RUN` 已删除；本节仅保留脚本包
> 导入（解压）与列表两个命令字，脚本执行统一走 `3.12` 的 `0x13`。
> 导出包签名机制（`signature.txt` + HMAC 校验）同步退役，导出/导入为普通 zip。

**描述**: PC 侧把编译后的脚本包 zip（布局 `script.js + metadata.json + apk/ + templates/`）
经 `adb push` 送到设备固定地址 `/sdcard/Android/data/com.dfm.probe/files/script_in/`，
设备端解压到 `files/script_store/{脚本名}/`、列出已导入脚本；执行走 `0x13`（见 3.12）。
**实现位置**: `JsEngine.java`（`unzip()` / `list()`）；`ProbeService.java` 薄壳转发。

#### 3.11.1 `0x0E CMD_SCRIPT_UNZIP` 解压脚本包

**前置条件**: zip 已由 PC 侧 `adb push` 到 `files/script_in/{脚本名}.zip`。

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `zip` | string | 是 | zip 文件名（相对 `script_in/`，自动去 `.zip` 后缀）；空回 `400 zip is required`，含 `/`、`\\`、`..` 回 `400 zip 含非法字符` |

**执行逻辑**: 解压前先清空 `script_store/{脚本名}/` 旧目录（重复导入幂等）；逐条目
canonical path 校验防路径穿越（Zip Slip）；解压后缺 `script.js` 回
`500 script.js not found in zip`。

#### 返回参数（`0x8E`）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `data.script` | string | 脚本名（= zip 文件名去扩展名） |
| `data.format` | string | 固定 `"js"` |
| `data.steps` | int | `metadata.json` 的 `steps` 数组长度 |
| `data.files` | int | 实际解压出的文件数 |
| `data.path` | string | 解压目标绝对路径 |
| `data.apks` | array\<string\> | `apk/` 子目录文件名列表（无则空） |
| `data.templates` | array\<string\> | `templates/` 子目录文件名列表（无则空） |

#### 3.11.2 `0x0F CMD_SCRIPT_LIST` 列出脚本

不带参数。返回 `script_store/` 下含 `script.js` 的目录：

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `data.scripts[]` | array\<object\> | 已导入脚本列表，无脚本时为空数组 |
| `scripts[].name` | string | 脚本名（目录名） |
| `scripts[].steps` | int | 步骤数；`metadata.json` 解析失败时为 `0` 并带 `error` 字段 |
| `scripts[].size` | int | `script.js` 字节数 |
| `scripts[].importedAt` | string | 导入时间（目录 mtime，`yyyy-MM-dd HH:mm:ss`） |


#### 3.11.3 `0x10 CMD_SCRIPT_RUN`（v2.14 已退役）

> **v2.14 起命令字删除**：旧 JSON 脚本引擎（`ScriptEngine.java`）随方案3退役
> （见 `docx/脚本方案3-设备端JS执行设计.md` §5），JS 脚本统一经 `0x13` 执行（`3.12`）。
> 设备端收到 `0x10` 回 `{"code":400,"message":"unknown cmd: 0x10","data":null}`
>（`0xFF` CMD_ERROR 帧）；service 端 `/api/probe/script-run` 端点同步删除（405）。
> 响应帧 `0x90` 不再出现。以下历史描述仅存档，供追溯旧版行为。
<details>
<summary>历史存档：0x10 JSON 引擎执行语义（v2.14 已删除）</summary>

</details>

#### 3.11.4 调用方式（v2.14 更新）

`DFM-service` 端串联端点（`routes/probe.py`）:

- `POST /api/probe/script-import` `{"deviceId":"...","zipPath":"D:\\log\\script_exports\\xxx.zip"}`
  —— `adb push` 到 `files/script_in/` 后发 `0x0E`，解压成功自动删设备端 zip。
- `POST /api/probe/script-list` `{"deviceId":"..."}` —— 发 `0x0F`。
- `POST /api/probe/script-run-js` `{"deviceId":"...","script":"xxx","repeat":1}` —— 发 `0x13`。
- `POST /api/probe/script-stop` `{"deviceId":"..."}` —— 发 `0x14`。

也可经通用端点 `POST /api/probe/message` 传 `cmd:14/15/19/20`（即 `0x0E`/`0x0F`/`0x13`/`0x14`）直发。

#### 注意

- **执行超时**: JS 脚本执行时长受帧协议响应超时限制（service 端 `RESPONSE_TIMEOUT = 120s`）；
  超长脚本（大 `repeat`、长 `interval`）会因响应超时失败；中途停止用 `/api/probe/script-stop`
  （`0x14` 独立连接，不受当前执行阻塞）。

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `script` | string | 是 | 脚本名（`script_store/` 下目录名）；不存在回 `400 script not found: <名>（先发 0x0E 解压脚本包）` |
| `repeat` | int | 否 | 重复轮数，默认 `1`，下限钳到 `1`，超过 `1000` 回 `400 repeat must be 1..1000` |

**执行语义**（与 `DFM-service` 服务端脚本引擎对齐）:

- 支持 `tap` / `longpress` / `swipe` / `input` / `installApk` / `deleteFolder` / `startApp` /
  `stopApp` / `uninstallApp` / `keyevent` / `volume` / `reboot` / `tts` / `accClick` /
  `runScript` / `condition`（分支）。
- `waitFor`（模板匹配）**不支持**：设备端无 OpenCV，遇到时该步骤失败，`logs` 中记录
  `设备端不支持模板匹配`。
- `input` 文本限 ASCII：非 ASCII 回该步骤失败（`input text 仅支持 ASCII 字符`）。
- `condition` 支持 `appInstalled` / `shell` / `time` / `accClick` 四种；`template` 条件
  不支持（同 `waitFor` 原因）。分支动作 `goto` / `stop` / `fail` / `runScript`，跳转上限
  100 次、嵌套深度上限 3。
  `dev`（可选，`/dev/videoN`，留空自动 `ls /dev/video*` 取第一个节点）、`mirror`（可选布尔，
  画面左右镜像补偿）。语义同 `0x11`（内部经 `srcPath` 指向脚本包内素材，首次部署返回中提示需重启设备）。
- `tap` / `longpress` / `swipe` 经 root shell `input tap` / `input swipe` 执行（坐标按
  `videoWidth/videoHeight` 与 `wm size` 实测分辨率换算）；`tts` / `accClick` 复用 `0x01` /
  `0x0D` 的设备端实现。
- **无论脚本成败都回 `code:200`**：由 `data.ok` / `data.error` / `data.logs` 表达结果，
  便于 PC 端拿全量逐步骤日志。

#### 返回参数（`0x90`）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `data.script` | string | 脚本名 |
| `data.ok` | bool | 整脚本是否全部成功（任一步骤失败即 `false`） |
| `data.error` | string \| null | 失败原因；成功为 `null` |
| `data.summary.rounds` | int | 实际执行轮数 |
| `data.summary.steps` | int | 脚本步骤总数 |
| `data.summary.ok` | bool | 同 `data.ok` |
| `data.summary.error` | string \| null | 同 `data.error` |
| `data.summary.durationMs` | int | 执行总耗时（毫秒） |
| `data.logs[]` | array\<object\> | 逐步骤日志 `{no: 步骤序, type: 步骤类型, ok: 成败, message: 说明}`；单条 `message` 超 200 字符截断 |
| `data.truncated` | bool | 日志条数达 500 上限被截断时为 `true` |

**成功响应**（示意）:

```json
{
  "code": 200,
  "message": "success",
  "data": {
    "script": "登录流程",
    "ok": true,
    "error": null,
    "summary": {"rounds": 1, "steps": 3, "ok": true, "error": null, "durationMs": 5230},
    "logs": [
      {"no": 1, "type": "startApp", "ok": true, "message": "started"},
      {"no": 2, "type": "input", "ok": true, "message": "text entered"},
      {"no": 3, "type": "tap", "ok": true, "message": "tapped 540,1200"}
    ],
    "truncated": false
  }
}
```

**应答顺序**（三命令字相同）: `ACK (0x06)` → `0x8E` / `0x8F` / `0x90`，两帧同帧序。

> v2.13 起 `0x0E` 支持**双格式脚本包**：zip 根含 `script.json` 走 JSON 引擎（本节），
> 含 `script.js` 走 JS 引擎（Rhino，返回 `data.format:"js"`，见「3.12」）。

#### 调用方式

`DFM-service` 端串联端点（`routes/probe.py`）:

- `POST /api/probe/script-import` `{"deviceId":"...","zipPath":"D:\\log\\script_exports\\xxx.zip"}`
  —— `adb push` 到 `files/script_in/` 后发 `0x0E`，解压成功自动删设备端 zip。
- `POST /api/probe/script-list` `{"deviceId":"..."}` —— 发 `0x0F`。
- `POST /api/probe/script-run` `{"deviceId":"...","script":"xxx","repeat":1}` —— 发 `0x10`。

也可经通用端点 `POST /api/probe/message` 传 `cmd:14/15/16` 直发。

#### 注意

- **执行超时**: 脚本执行时长受帧协议响应超时限制（service 端 `RESPONSE_TIMEOUT = 120s`）；
  超长脚本（大 `repeat`、长 `interval`、`time` 条件长轮询）会因响应超时失败，
  请控制单次执行时长。
- **响应大小**: 日志上限 500 条 + 单条 200 字符，通常远小于 65535 字节单帧上限；
  极端超长仍由帧层兜底改写 `500 response too large: N`。
- **root 依赖**: `tap` / `swipe` / `installApk` 等步骤经 root shell 执行，设备未 root 时
  对应步骤失败并在 `logs` 记录原因。

### 3.12 设备端 JS 脚本引擎 `0x13` / `0x14`（v2.13，方案3 P0）

**描述**: 设备端内嵌 Mozilla Rhino 1.8.1（解释模式，`classes2.dex`），可执行任意 JS
脚本（`script_store/{脚本名}/script.js`）。PC 侧未来由 JSON→JS 编译器生成脚本
（设计文档：`docx/脚本方案3-设备端JS执行设计.md`），现阶段可手写。脚本在头部声明
`var apiVersion = 1;` 作为 API 契约，缺失或高于设备支持版本时拒执行。
**实现位置**: `JsEngine.java`（独立引擎，`unzip()` / `run()` / `stop()`）；
`ProbeService.java` 的 `execute()` 新增两分支薄壳转发；`0x0E` 经 `jsZipHasEntry`
探测 `script.js` 自动分流（双格式并存，旧 JSON 脚本不受影响）。

#### 3.12.1 `0x13 CMD_SCRIPT_RUN_JS` 执行 JS 脚本

| 字段 | 类型 | 必填 | 说明 |
| --- | --- | --- | --- |
| `script` | string | 是 | 脚本名（`script_store/` 下目录名）；不存在回 `400 script not found: <名>（先发 0x0E 解压脚本包）` |
| `repeat` | int | 否 | 执行轮数，默认 `1`，范围 `1..1000`；每轮重新执行顶层 `var` 声明，无跨轮状态泄漏 |

**返回参数（`0x93`）**（结构与 `0x90` 一致）:

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `data.script` | string | 脚本名 |
| `data.ok` | bool | 全部轮次无异常时 `true` |
| `data.error` | string \| null | 失败原因（Rhino 异常定位到 `script.js:行号: 消息`；0x14 停止时为 `脚本已停止（0x14）`） |
| `data.summary` | object | `{rounds,steps,ok,error,durationMs}` |
| `data.logs[]` | array | `dfm.log(...)` 收集的日志 `{no,type,ok,message,durationMs}`；上限 500 条，单条 200 字符 |
| `data.truncated` | bool | 日志条数达上限被截断时 `true` |

#### 3.12.2 `0x14 CMD_SCRIPT_STOP` 停止 JS 脚本

不带参数，幂等。置停止标志 + 中断脚本线程；Rhino 指令观察者
（`instructionObserverThreshold`）与可中断 `sleep` 在解释模式下均响应停止。

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `data.stopping` | bool | 固定 `true` |
| `data.wasRunning` | bool | 调用停止时脚本线程是否存活 |
| `data.forceAbandoned` | bool | 停止后 3s 线程仍未退出（无法安全强杀的卡死线程，如自引用原型链）时 `true`，已放弃该线程放行后续脚本 |

#### 3.12.3 dfm 宿主函数集（全局直接可用）

`tap(x,y[,duration])` / `swipe(x1,y1,x2,y2[,duration])` / `longpress(x,y[,duration])`
（优先无障碍手势 `dispatchGestureStroke`——坐标按脚本视频基准自动缩放并钳制到屏幕边界
（v2.20，防跨分辨率回放负坐标抛 `Path bounds must not be negative`），派发失败回退 root `input`）· `input(text)`（ASCII，中文待 P2）·
`keyevent(code)` · `accClick({id,text,desc,withinId,index})`（无障碍，返回信封；v2.17 可选 `withinId` 容器限定、`index` 命中序号，失败返回 `undefined`；v2.18 起 `index` 支持整数/整数字符串/关键字文本如 `{执行次数}`）· `sleep(ms)`（可被 0x14 中断）·
`shell(cmd,root,timeout)`（返回 `{exit,stdout,stderr,truncated}`）· `speak(text)`（TTS）·
`startApp(pkg[,activity])` / `stopApp(pkg)` / `installApk(name)` / `uninstallApp(pkg)` ·
`deleteFolder(path)`（限 `/sdcard`、`/storage`）· `reboot()` · `screenSize()`（返回 `{width,height}`）·
`log(...)`（写入返回日志）· `randomDigits(n)`（1..18 位随机数）。

#### 调用方式

`DFM-service` 端串联端点（`routes/probe.py`）:

- `POST /api/probe/script-run-js` `{"deviceId":"...","script":"xxx","repeat":1}` —— 发 `0x13`。
- `POST /api/probe/script-stop` `{"deviceId":"..."}` —— 发 `0x14`（独立 TCP 连接，
  不受正在执行的 `0x13` 阻塞）。

也可经通用端点 `POST /api/probe/message` 传 `cmd:19/20`（0x13/0x14）直发。

#### 注意

- **双引擎并存**: `0x10`（JSON 引擎）与 `0x13`（JS 引擎）并存；同一脚本名下
  `script.json` 与 `script.js` 互不干扰。P3 迁移完成后 JSON 引擎退役。
- **执行超时**: 同 `3.11`，受帧协议 `RESPONSE_TIMEOUT=120s` 限制；超长脚本先发
  `0x14` 停止再重新执行。
- **停止语义**: 卡死线程放弃后其 `join` 循环退出，返回不再等待；孤儿线程为 daemon，
  不阻止进程退出。
- **Rhino 资源**: `org/mozilla/javascript/resources/*.properties`（本地化错误消息）随
  APK 根打包；缺失时 Rhino 回退英文默认消息。

### 3.13 文本操作 `0x15`（v2.21）

对**当前焦点输入框**执行无障碍文本操作，替代纯 `keyevent` 无法完成的选区类编辑
（Android 9/11 的 `input` 命令不支持组合键，无法合成 Ctrl+A/C/V）。

- **请求**: `{"op":"..."}`，op 取值：

| op | 语义 | 实现 |
| --- | --- | --- |
| `clear` | 清空输入框 | 逐字符 SET_SELECTION+CUT 循环（guard `maxBackspace`，默认 300），仍剩文本时回退 `ACTION_SET_TEXT("")` |
| `selectAll` | 全选 | `ACTION_SET_SELECTION(0,len)` |
| `copy` | 复制 | 无选区时先全选，再 `ACTION_COPY` |
| `cut` | 剪切 | 无选区时先全选，再 `ACTION_CUT` |
| `paste` | 粘贴 | 剪贴板为空回 `404`；否则 `ACTION_PASTE` |
| `moveHome` / `moveEnd` | 光标到行首/行尾 | `ACTION_SET_SELECTION(pos,pos)` |
| `deleteEnter` | 删光标前一行 | 逐字符 CUT 遇换行停；CUT 无效回退 `ACTION_SET_TEXT` 重写 |
| `backspace` / `deleteAll` | 删光标前一字符 / 删光标前全部 | 逐字符 CUT；CUT 无效回退 `ACTION_SET_TEXT` 重写（内部 op，脚本用 `clear` 即可） |
| `insert` / `insertHome` / `insertEnd` | 光标处/行首/行尾插入文本 | 借剪贴板通道（写剪贴板→PASTE→恢复），需带 `{"text":"..."}`（JS 宿主 `insertText(where,text)`，PC 端脚本暂无对应步骤） |

- **焦点查找**: 服务 `findFocus(FOCUS_INPUT)` → 无焦点时取活动窗口组件树第一个
  `isEditable` 节点兜底 → 仍无则 `404 无焦点输入框（请先点击输入框获得焦点）`。
- **应答**: `data = {"op":...,"applied":true/false,"textLength":N,"text":"操作后文本"}`；
  操作被输入框拒绝且无法回退时 `500 输入框不支持该操作（…的无障碍 ACTION 返回 false）`。
- **兼容性注意**:
  - **WebView 网页输入框**（chromium 虚拟视图节点）普遍不支持
    `SET_SELECTION/CUT/COPY`，本组操作会失败——网页输入请用 `input` 步骤（注入）。
  - 部分 ROM 自定义输入框不支持 `SET_SELECTION/CUT/COPY`（实测 ztl 自定义
    EditText），清除/删除类已自动回退 `ACTION_SET_TEXT` 重写；全选/复制/剪切/光标
    移动类在这类框上不可用（applied=false 或 500）。
  - 标准 EditText / 系统输入框全部支持。
- **JS 宿主**: `textOp("clear")` 等（返回 `data` 对象，失败 `undefined`，
  与 `accClick` 风格一致）；`insertText("cursor|home|end", "文本")`。
- **PC 端脚本步骤**（`DFM-service`，见 API 文档 v2.8.5）：`clearText`（清除输入）、
  `selectAllText`（全选文本）、`copyText`（复制文本）、`cutText`（剪切文本）、
  `pasteText`（粘贴文本）、`moveCursorHome`（光标到行首）、`moveCursorEnd`
  （光标到行尾）、`deleteEnter`（删除前一行），映射关系
  `clearText→clear`、`moveCursorHome→moveHome`、`moveCursorEnd→moveEnd`，其余同名；
  前端「脚本录制」页新增「文本操作」按钮分类，分支动作同样可选。



| `code` | 含义 | `data` | 典型 `message` |
| --- | --- | --- | --- |
| `200` | 成功 | 业务数据对象 | `success` |
| `400` | 请求参数错误 | `null` | `text must be a string`、`empty text`、`serial is required`、`serial must be a plain device path`、`serial port not found: <path>`、`baud must be one of: ...`、`parity must be none / odd / even`、`dataBits must be 5 / 6 / 7 / 8`、`stopBits must be 1 / 2`、`serial session not opened`、`serial read thread stopped`、`mode must be text / hex`、`payload is required`、`payload is empty`、`hex payload must have even length`、`hex payload has invalid digit: ..`、`times must be 0..10000 (0 = until stopped)`、`interval must be 0..60000ms`、`command is required`、`timeout must be 1..120 seconds`、`camera not found: <id>`、`id/text/desc 至少填一项`、`id/text/desc 每项最长 200 字符`、`zip is required`、`zip 含非法字符`、`script not found: <名>（先发 0x0E 解压脚本包）`、`script steps is empty`、`repeat must be 1..1000`、`file is required (file name only)`、`file not pushed to device: <路径>`、`unsupported file type: .<ext>`、`cameraId (number) or dev is required`、`dev must match /dev/video<id>`、`camera node missing: <dev>, available: <节点列表>`、`file 仅支持 media/ 下的文件名: <file>`、`脚本包内找不到媒体文件: media/<file>`、`设备上没有可用的 video 节点（ls /dev/video* 为空）`、`dev 必须为 /dev/video<数字>: <dev>`、`unknown cmd: 0x7e` |
| `404` | 无障碍点击未命中 | `null` | `无障碍树未找到节点（…）；请确认目标界面在前台` |
| `500` | 设备端内部错误 | `null` | `version unavailable`、`tts timeout`、`device info failed: <异常>`、`serial cmd failed: <异常>`、`stty failed (exit N): ...`、`screencap failed (direct and su)`、`camera permission not granted (PC: pm grant ...)`、`no camera on device`、`camera open timeout`、`capture session timeout`、`capture timeout`、`accessibility service not enabled (已在设备上打开无障碍设置页，请启用 DFM Probe 后重试)`、`no active window for accessibility`、`节点不支持 ACTION_CLICK 且手势派发失败（clickable=false, dispatchGesture=false）`、`zip not found in script_in: <名>.zip`、`script.json not found in zip`、`zip entry escapes target dir: <条目>`、`external files dir unavailable`、`cmd failed: <异常>`、`media converted to 0 frames`、`image decode failed: <文件名>`、`video has 0 decodable frames: <文件名>`、`su script timeout`、`cam cmd failed: <异常>`、`response too large: N` |

---

## 四、边界与注意

- **数据区上限**: 长度字段为 2 字节（低字节在前），单帧最多 65535 字节。
  响应超过 65535 字节时，`ProbeService.java:275-278` 把整帧改写为统一格式的
  `{"code":500,"message":"response too large: N","data":null}`，不截断、不丢帧。
  请求数据区超过 65535 字节时，PC 侧 `pc/probe_test.py:65-68` 的 `pack_frame` 抛 `ValueError` 拒绝组帧；
  设备端 `ProbeService.java:615-618` 的 `sendFrame` 同样拒绝超长帧。
- **非对象数据区**: 数据区不是 JSON 对象（如 `[]`）时，`ProbeService.java:254-261` 丢弃该帧
  且不回 ACK，调用方等待 ACK 超时。
- **重复帧序**: 同一帧序重传只回 ACK、不重复执行业务（`ProbeService.java:262-267`），
  避免 TTS 被念两遍。
- **未知命令**: `0x7E` 等未登记命令走 `0xFF CMD_ERROR`，应答数据区为统一格式的
  `{"code":400,"message":"unknown cmd: 0x7e","data":null}`（`ProbeService.java:271`、`:286-288`）。
- **无关闭连接命令字**: 旧 `CMD_QUIT (0x05)` 已删除，连接由 PC 侧主动关闭，设备端服务常驻。
- **TTS 依赖**: 朗读成功需设备已安装可用的系统 TTS 引擎；无真机时此项未做端到端验证。
- **设备详细信息依赖**: `0x02` 的串口 / 摄像头 / 外设列表与 `sn` 依赖真机系统是否允许读取
  `/dev`、`CameraManager`、`InputManager` / `UsbManager`；不可读时降级为空数组或 `Unknown`，
  无真机时列表内容未做端到端验证，且可能与 PC 侧 `adb shell` 采集口径不同。
- **串口会话依赖**: `0x04` / `0x03` / `0x05` / `0x07` 要求设备已 root 且串口节点（如 `/dev/ttyS1`）可读写；
  `stty` 配置失败或 `open` 被拒通常回 `500 serial cmd failed`。Android 设备 `stty` 是否支持
  `csN` / `parenb` / `parodd` / `cstopb` 选项、`RandomAccessFile.read` 阻塞时 `0x07` 的关闭行为
  均未真机验证；旧版一次性读取的真机刷卡数据见 `3.4` 末尾历史记录。
  模块若走 WG 输出模式（CST 引脚选择 W26/W34）则 UART TXD 无数据，读串口恒为空。
- **Shell 依赖**: `0x08` 以应用身份执行时受 Android 沙箱限制，`pm` / `dumpsys` 等特权命令需
  `root: true`；设备未 root 时 `su 0 sh -c` 执行失败回非零 exit 或空输出（不视为探针错误）。
- **截图依赖**: `0x09` 应用身份 `screencap` 在部分 ROM 上被静默拒绝（输出 0 字节），
  已实现自动回退 `su` 兜底（v2.20：root 拷贝到应用目录，兼容非标准 `su`）；固件把
  `su` 限制在 `shell` 域（`untrusted_app` 域执行即 `not found`）时设备端两条路线均失败，
  服务端 `/api/probe/capture` 自动回退 PC 端 `adb exec-out screencap`（`via:"adb"`）；
  adb 也不可达时才回 `500 screencap failed (direct and su)`。
- **拍照依赖**: `0x0A` 需先由 PC 端 `pm grant com.dfm.probe android.permission.CAMERA` 授予运行时权限
  （`DFM-service` 的 `/api/probe/capture` 已自动执行）；摄像头被占用或无摄像头分别回
  `500 cmd failed` / `500 no camera on device`。
- **无障碍依赖**: `0x0C` / `0x0D` 需在设备「设置 → 无障碍」里手动启用「DFM Probe」服务（无法静默授予），
  未启用回 `500 accessibility service not enabled`（并自动拉起设置页）；部分 ROM 对无障碍进程有额外限制
  （如被省略号策略杀掉），服务被杀后 `sInstance` 为空，同样回该错误；组件树截断见 `3.9`；
  `0x0D` 匹配与点击规则见 `3.10`。
- **版本来源**: `data.version` 来自 `DFM-probe/AndroidManifest.xml` 的
  `android:versionName`（当前 `1.0`），升级版本时改此处即可，代码无需改动。
- **部署要求**: 本版命令字为破坏性变更，新 `DFMProbe.apk` 必须与新
  `DFM-service/routes/probe.py`、`DFM-probe/pc/probe_test.py`、`DFM-frontend` 一起使用，
  旧版三端不兼容。
- **离线脚本依赖**: `0x0E` / `0x0F` / `0x10` 需新版 APK（含 `ScriptEngine.java`）；
  `tap` / `swipe` / `installApk` 等步骤需设备已 root（root shell `input` / `pm` 执行）；
  `tts` / `accClick` 步骤复用 `0x01` / `0x0D`（后者需无障碍服务已启用）；
  `waitFor` / `condition.template` 设备端不支持（无 OpenCV），遇到时该步骤失败。
  三命令字**未真机端到端验证**（编译与静态校验通过，见「五」）。
- **JS 脚本依赖（v2.13，方案3 P0）**: `0x13` / `0x14` 及 `0x0E` 双格式需 v2.13+ APK
  （内嵌 Rhino 1.8.1 `classes2.dex` + `JsEngine.java`，`assets/dfm.js` 随包）；
  JS 脚本须在头部声明 `var apiVersion = 1;`（缺失或更高版本拒执行）；
  宿主函数集：`tap/swipe/longpress/input/keyevent/accClick/sleep/shell/speak/startApp/
  stopApp/installApk/uninstallApp/deleteFolder/reboot/screenSize/log/randomDigits`；
  `tap` / `swipe` / `shell` 等需 root；`accClick` / `speak` 需对应服务已启用；
  `input` 仅 ASCII（中文输入待 P2 Unicode 链路）。已真机端到端验证（见「五」）。
  v2.17：`accClick` 支持 `{id,text,desc,withinId,index}`（`withinId` 容器限定、`index`
  命中序号 0=首个/负数倒数，失败返回 `undefined`）；`accExists` 支持 `withinId`（容器不存在返回 false）。
  v2.18：`accClick` 的 `index` 支持整数字符串与关键字文本（如 `{执行次数}`，运行期展开，
  非法回退 `0`）；`{执行次数}` 改为 count 循环内第几次执行（运行期 `__iterNo`，与 PC 一致，
  修正此前编译期常量不随 count 递增的偏差）。

---

## 五、验证记录

| 项 | 结果 | 证据 |
| --- | --- | --- |
| Java 编译 + APK 重建 | `build.ps1` 全通过，`apksigner verify` v1/v2/v3 均 `true` | `.reasonix/logs/device_detail_build.log` |
| 编译产物静态校验 | `javap -c -p -constants` 确认 `CMD_HEARTBEAT` / `CMD_TTS` / `CMD_DEVICE_INFO` / `CMD_SERIAL_READ`、统一信封字符串、`MAX_DATA = 65535`、12 个设备信息字段名及串口读取相关字符串 | `DFM-probe/dist/javap_device_detail.txt` |
| APK 产物校验 | `classes.dex` 含 `0x02` 采集相关字符串常量（串口前缀、摄像头/外设 API 键），且与构建目录 dex 的 SHA256 一致；PASS / 0 问题 | `.reasonix/logs/verify_apk_device_detail.py`、`.reasonix/logs/verify_apk_device_detail.log` |
| 三端帧格式一致性 | 三侧（Java / `probe.py` / `probe_test.py`）在空 ACK、心跳响应、设备详细信息响应、TTS 长文本、中文、255 / 256 / 65535 字节上 hex 完全一致；65536 字节均拒绝；半包/粘包/CRC 错帧/大帧解帧通过 | `.reasonix/logs/verify_frame_v2.py`、`.reasonix/logs/verify_frame_v2.log` |
| 设备端分支夹具 | `execute` / `deviceInfo` / 采集方法 / `handleFrame` 逐字提取编译，覆盖心跳成功、0x02 全字段、单项采集降级、TTS 参数校验、未知命令、去重、超长改写 | `.reasonix/logs/verify_device_detail_branch.py`、`.reasonix/logs/verify_device_detail_branch.log` |
| PC 与服务纯函数（放宽前，历史记录） | `py_compile`、`pack_frame` 边界、`/probe/message` 对 `cmd=2` 放行、其余命令字回 400 且不发帧、三侧组帧字节一致 | `.reasonix/logs/device_detail_service_scope.py`、`.reasonix/logs/device_detail_service_scope.log` |
| `0x03` 串口读取放行与帧格式（放宽前，历史记录） | `/probe/message` 对 `cmd=3` 放行且参数透传、`0x04`/`0x05`/`0x06`/`0x07`/`0x7E`/`0x80`/`0x83`/`0xFF`/255 回 400 且不发帧、`0x03`/`0x83` 三侧组帧字节一致（35 PASS / 0 FAIL） | `.reasonix/logs/verify_serial_read.py`、`.reasonix/logs/verify_serial_read.log` |
| 前端构建（串口会话前，历史记录） | `npm run build` 通过，产物含「串口读取」「读取 (0x03)」「心跳 (0x00)」「设备详细信息 (0x02)」「TTS 语音朗读」 | `.reasonix/logs/serial_read_frontend_build.log` |
| 实机端到端（`0x03` 一次性读取，历史记录） | **通过**：设备 `202600298120` 已 root，`/dev/ttyS1` / `9600`，`ACK (0x06)` → `0x83` 帧序与统一信封正常，两次刷卡读到 9 字节帧并完成 BCC 校验 | `.reasonix/logs/serial_read_real_device.md` |
| 实机端到端（`0x00` / `0x01` / `0x02`） | **未做**：无剩余设备的对应验证 | 需在有设备时执行 `python pc/probe_test.py --device <deviceId>` 并核对应答信封 |
| 自定义发送（0x00~0xFF 放行） | 后端 `py_compile` + 端点抽样 0x00~0xFF 放行且透传、越界 cmd 与非对象 data 回 422、65536 字节拒绝、空 deviceId 回 400（28 PASS / 0 FAIL）；前端 `npm run build` 通过 + `sendCustom` 边界与产物字符串检查（35 PASS / 0 FAIL） | `.reasonix/logs/custom_send_verify.py`、`.reasonix/logs/custom_send_verify.log`、`.reasonix/logs/custom_send_frontend_check.js`、`.reasonix/logs/custom_send_frontend_check.log`、`.reasonix/logs/frontend_build_custom_send.log` |
| 文本操作 `0x15`（v2.21，2026-12-07） | **真机端到端通过**（rk3568 192.168.2.249:5555，ztl.helper WiFiActivity 原生 EditText）：三轮调优后 clear（'abc123'→''）/ backspace（'abc123'→'abc12'）/ deleteAll（→''）/ insertHome（'world'→'>>world'）全过；WebView 输入框（Via 搜索框）不支持 SET_SELECTION/CUT/COPY 确认失败（文档已标注限制）；`py_compile` + 编译器产物校验 + `npm run build` 通过 | 直连 `.probe_min.py` 会话记录 |
| 串口会话（`0x03`/`0x04`/`0x05`/`0x07`） | 设备端 `build.ps1` 完整编译签名（EXIT=0，APK 20954→25050 bytes）+ `javap` 确认 `0x04`/`0x05`/`0x07` 与 `MAX_SERIAL_BUFFER=65536` + JVM 反射 harness（33 PASS / 0 FAIL）+ 源码静态断言（45 PASS / 0 FAIL）；PC `probe_test.py` 16 个参数校验用例与三侧组帧字节一致性（20 PASS / 0 FAIL）；前端 `npm run build` EXIT=0 + 抽取两处组件函数在 mock 环境跑边界与产物字符串（126 PASS / 0 FAIL）；后端 `py_compile` EXIT=0 | `.reasonix/logs/build_serial_session.log`、`.reasonix/logs/javap_serial_session.log`、`.reasonix/logs/SerialLogicHarness.java`、`.reasonix/logs/serial_logic_harness.log`、`.reasonix/logs/verify_serial_session_static.py`、`.reasonix/logs/verify_serial_session_static_run.log`、`.reasonix/logs/FrameBytesHarness.java`、`.reasonix/logs/frame_bytes_java.txt`、`.reasonix/logs/verify_frame_bytes.py`、`.reasonix/logs/verify_frame_bytes.log`、`.reasonix/logs/frontend_build_serial_session.log`、`.reasonix/logs/serial_session_frontend_check.js`、`.reasonix/logs/serial_session_frontend_check.log` |
| Shell/截图/拍照（`0x08`/`0x09`/`0x0A`） | 设备端 `build.ps1` 完整编译签名（EXIT=0，含 CAMERA 权限声明）；服务端 `probe.py` `py_compile` EXIT=0；前端 `npm run build` EXIT=0；**真机端到端通过**（rk3568_r Android 11，2026-11-15）：心跳 version 1.0、shell 应用/root 身份（`uid=10120`/`uid=0(root)`）、空白命令回 `400 command is required`、截图 `via=su` PNG 800x1280 360065 字节、拍照 GhostActivity 窗口内 JPEG 1920x1080 745384 字节（cameraId 0，文件签名与 SOF 尺寸均已核验）；`/api/probe/capture` 新端点逻辑与实测路径一致（am start → 1s → 发帧），待服务重启后走端点复测 | `.DFM_Model/logs/` 构建与编译日志、`verify_capture_e2e.ps1` / `verify_capture_msg.ps1` / `verify_camera1.ps1`（不入库） |
| PC 侧摄像头列表 / 拍照读走即删（v2.5 补充） | **真机通过**（192.168.0.34:5555，rk3568_r Android 11，2026-11-15）：`/api/probe/cameras` 返回 2 个摄像头（0 后置 / 1 前置，1920x1080）；`kind=photo` 响应带 base64（JPEG `ffd8ffe1`）、`deleted=true`，设备端 `photo_*.jpg` 前后 `ls` 对比确认新照片已删除，历史遗留 4 张一并清理；`kind=screenshot` 仍只返回 path 且文件存在。后端 26 项边界用例 PASS / 0 FAIL，前端 `npm run build` EXIT=0 | `.DFM_Model/logs/test_probe_cameras_capture.py`、`verify_probe_capture_real.py`（不入库） |
| JS 脚本引擎（v2.13，方案3 P0，2026-11-28） | 设备端 `build.ps1` 全通过（Rhino 1.8.1 → `classes2.dex` + i18n properties + `dfm.js`，apksigner v1/v2/v3 均 `true`）；`/d/uTools/DFM-service/routes/probe.py` 新端点 `py_compile` EXIT=0；**真机端到端通过**（202600210090，1920x1080）：`0x0E` 双格式导入（`format:js`）、`0x13` 执行 benchjs（screenSize/randomDigits/tap/shell/sleep，repeat=1/2 无跨轮状态泄漏）、`0x14` 停止 longjs（`stopping:true`、tick 0~3 后 `脚本已停止（0x14）`、durationMs≈4s、forceAbandoned=false） | 直连 TCP 测试 harness（临时脚本不入库）；测试脚本 benchjs/diag4js/longjs |
| 无障碍点击重名定位（v2.17，2026-12-04） | **真机端到端通过**（192.168.0.35:42579，com.tencent.yolov11ncnn 主菜单，recycler\_view 下 12 个重名 `…:id/add` 卡片按钮）：直连 21104 帧协议 8/8 用例 PASS——空参回 `400 id/text/desc 至少填一项`；`dryRun` `matchCount=12`；`index=2`→`targetBounds 970,376,1415,609`（第3卡）、`index=-1`→末卡 `1435,882`、`index=-2`→倒数第2卡；`index=99`→`404 命中 12 个节点，index=99 超出范围（有效 -12 ~ 11）`；`withinId=recycler_view index=1`→第2卡 `505,376`；`withinId=tabs`（容器内无目标）→`404 未找到节点（含 withinId=…）`；`withinId=不存在`→`404 withinId 容器未找到`。服务端 `py_compile` EXIT=0、校验/编译器/归一化用例全过、前端 `npm run build` EXIT=0、`build.ps1` 打包安装成功 | 直连 TCP 测试 harness（临时脚本已删）；APK `DFMProbe.apk`（自动复制至 `DFM-service/data/apk/`） |

> 除旧版 `0x03` 一次性读取已真机端到端验证（历史记录）外，上述验证均为编译、静态与帧仿真级别；
> v2.4 串口会话（打开串口、后台持续读、循环发送、CLOSE 停线程）**未在真机端到端验证**，
> 心跳版本值、TTS 朗读成功与否、串口 / 摄像头 / 外设列表的实际内容也需在真机上确认。
> v2.5 新增的 `0x08` / `0x09` / `0x0A` 已真机端到端通过（含 GhostActivity 前台窗口拍照），
> 结果见「五」对应行；`/api/probe/capture` 及 v2.5 补充的 `/api/probe/cameras`、拍照读走即删
> 已通过离线直调与真机验证，运行中的 DFM-service 需由用户重启后才加载新代码。

---

## 六、相关文档

| 文档 | 说明 |
| --- | --- |
| `DFM-probe_README.md` | 工程说明、命令字表、实机验证结果 |
| `DFM-probe_FEATURES.md` | 功能清单 |
| `probe与service通讯协议.md` | 帧结构、CRC、ACK/重试/去重/超时机制 |

> `0x00` / `0x80`、`0x01` / `0x81`、`0x02` / `0x82`、`0x03` / `0x83` 已同步登记到根目录帧协议、本文、
> `DFM-probe_README.md`、`DFM-probe_FEATURES.md`；本文为当前完整接口清单。
