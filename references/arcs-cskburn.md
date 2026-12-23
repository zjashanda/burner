# arcs / cskburn（CSK6012，Linux x86_64）

## 1. 适用范围

- 芯片：`arcs` / CSK6012
- 项目：Dooya 窗帘（`CSK6012_Combo` 只是 USB 音频枚举名，不是芯片或项目名）
- 工具：`cskburn` 2.0.9，ELF 64-bit LSB pie executable，x86-64
- 固件：`fw-all-20261214-v1.0.1.bin`，4,539,840 B
- Profile：`scripts/profiles/arcs-dooya.json`
- 驱动：`external-tool`（arcs 是这套通用外部工具驱动的第一个实例；`arcs-cskburn` 保留为历史别名）

## 2. 平台限制（硬规则）

`cskburn` 2.0.9 是 Linux ELF，**只能在 Linux x86_64 节点执行**。

- 不允许用 Windows 的 `cskburn.exe` 替代
- 允许 Windows 上做只读计划/预检，但写阶段必须先切到 Linux 节点
- driver 会读取工具头 4 字节，不是 `\x7fELF` 就直接拒绝
- driver 在 Windows 上直接拒绝，不会尝试运行 `.exe`

## 3. 资产

| 资产 | bytes | sha256 |
|---|---:|---|
| `arcs-cskburn` | 464488 | `2a875d41f13a6226e663e74641a0e3bd898aa283bd9b63a476036398023d81e0` |
| `arcs-dooya-fw-all-20261214-v1.0.1` | 4539840 | `35d119e0a799316027132a84da6ef2707a56143ffb32dc415eb50b68f4c9749b` |

OSS 不可变路径：

```text
noahsark/assets/burn/arcs/cskburn/2.0.9/cskburn
noahsark/assets/burn/arcs/dooya-fw-all/20261214-v1.0.1/fw-all-20261214-v1.0.1.bin
```

## 4. 命令与参数

Profile 使用：

```bash
cskburn -C arcs -s /dev/ttyACM5 -b 1500000 --verify-all 0x0 fw.bin --unlock
```

说明：

- `-C arcs`：芯片族
- `-s /dev/ttyACM5`：串口烧录口
- `-b 1500000`：串口波特率
- `--verify-all`：烧后校验
- `0x0`：写入地址
- `--unlock`：解锁 flash

NOAH-697 的会话记录曾写成 `-u 1500000`；`cskburn --help` 明确 `-u` 是 USB 选择器，`-b` 才是串口波特率。Profile 以 `--help` 为准使用 `-b`。换工具版本前必须重新核对帮助和实测输出。

## 5. 执行链路

```text
preflight -> burn:arcs -> verify:arcs -> receipt
```

- `preflight`：枚举 `/dev/ttyACM*`、校验工具/固件 sha256/bytes
- `burn:arcs`：运行 cskburn；同时抓烧录口和日志口
- `verify:arcs`：捕获 `/dev/ttyACM0` @921600，要求出现 `AP main loop cnt`
- `receipt`：汇总命令、工具/固件 sha、md5、范围字节、检查项和串口证据

没有外部继电器。Profile 的 `control.kind` 是 `manual`；cskburn 自己负责复位目标。不要套用 TCL/HISI 的 `uut-*` 命令或上下电时序。

## 6. PASS 判定

全部满足才算 PASS：

- 工具退出码 0
- 输出包含 `Finished`
- 最后进度达到 `100.00%`
- md5 为 `6b35a69f28a3a7623a025dd18f7641f8`
- md5 范围字节数为 `4539840`
- 烧后日志出现 `AP main loop cnt`

任一项不一致只能是 FAIL，不得用“看起来烧完了”代替。

## 7. 失败排查

| 现象 | 优先检查 |
|---|---|
| 没有日志 | 日志口是否是 `/dev/ttyACM0` @921600；设备是否仍在工厂模式；是否已重新上电；USB 声卡还在但所有 ACM 全 0 字节时按 7.1 复位 |
| 工具打不开串口 | `/dev/ttyACM5` 是否存在；当前用户是否有读写权限；端口是否被占用 |
| 工具拒绝启动 | 工具是否 ELF；是否在 Windows 上误跑；sha256 是否匹配 |
| 不进 boot | 检查烧录口和日志口是否接反；检查 cskburn reset 时序；必要时重新插拔 |
| 校验失败 | 固件 sha/bytes 是否匹配；md5 是否与基线一致；flash 是否被锁 |
| 进度不到 100% | 串口掉线、供电不稳、波特率错误或工具超时 |

### 7.1 AP 挂死（串口全静默）的复位

判据（三条同时成立）：`lsusb` 仍有 `8765:5678`、`aplay -l` 仍有 `card 2: CSK6012Combo`、`/dev/ttyACM0..ACM4` 在所有波特率下读取 0 字节。说明 USB gadget 还活着但 AP 应用没跑，不是接错口。

复位（**不写 flash**，只进 update mode 再复位）：

```bash
~/.ark/assets/arcs-cskburn/2.0.9/cskburn -C arcs -s /dev/ttyACM5 -b 1500000 --chip-id
# 期望：Entering update mode... / chip-id: <16 hex> / Detected flash size / Resetting... / Finished
stty -F /dev/ttyACM0 921600 raw -echo; timeout 5 cat /dev/ttyACM0
```

实测（2026-12-24，NOAH-755，节点 `aitestu`）：复位前 ACM0-ACM4 全 0 字节、声卡正常；`--chip-id` 返回 `1BC03B6BBDC95620` 并 `Resetting... Finished`，复位后 ACM0 立即恢复 `I/wakeup_algo` 日志。复位后等 10-15 s 再跑用例。

`--chip-id` 只读芯片 ID 并复位，不修改任何分区；不要用 `--erase` 或整片烧录来“修复没日志”。

## 8. 证据与来源

- 任务：NOAH-697
- 节点：`aitestu`
- 原始工具：`/home/aitestu/workspace/tasks/NOAH-697/assets/cskburn`
- 原始日志：`/home/aitestu/workspace/tasks/NOAH-697/result/202612211009/burn_logs/cskburn.log`
- 原始结果：100.00%，md5 `6b35a69f28a3a7623a025dd18f7641f8`，`Finished`
- 首次用 burner 包装执行时，仍需在同一台架做一次回归；原始 cskburn 成功不等于包装链路已实测。
