# YOLO 屏幕区域识别 + 键鼠自动化原型（Windows / Python / PySide6）

一个可运行的 Windows 桌面原型：

- **屏幕区域读取**：鼠标框选一块屏幕区域 → 定时抓取预览（固定 5 帧/秒）→ 可冻结当前帧
- **图像上传 + YOLO 识别**：拖入/打开 png/jpg/bmp，或对区域截图做检测；可选 `.pt` / `.onnx` 模型
- **彩色标注**：每个类别固定颜色，画框 + 类别名 + 置信度，并带图例
- **统计**：每个类别的数量与最高置信度
- **实时鼠标坐标**：窗口左下方固定显示鼠标绝对坐标 + 相对识别区域左上角的坐标
- **自定义键鼠脚本**：加载 `.py`，**真实**注入键盘鼠标动作（移动/点击/滚轮/按键/组合键/文本），带停止、急停与异常隔离

技术栈：Python + PySide6（GUI）+ ultralytics YOLO（推理）+ mss（屏幕抓取）+ pynput（输入监听）+ Win32 `SendInput`（输入注入）。

> 默认在 CPU 上运行，不需要 GPU。

---

## 1. 目录结构

```
outputs/
├─ main.py                  # 入口
├─ run.bat                  # Windows 启动脚本
├─ requirements.txt
├─ README.md
├─ app/
│  ├─ __init__.py
│  ├─ main_window.py        # 主界面：区域/图片/模型/统计/脚本
│  ├─ region_selector.py    # 全屏框选遮罩（多显示器、物理像素）
│  ├─ capture.py            # mss 区域抓取
│  ├─ detector.py           # ultralytics 封装（延迟导入）
│  ├─ display.py            # 彩色框 / 标签 / 图例绘制
│  ├─ input_api.py          # SendInput 注入 + 全局键鼠状态监听
│  ├─ script_runner.py      # 脚本进程的启动 / 停止（强杀）/ 输出转发
│  ├─ script_host.py        # 子进程入口：真正执行用户脚本并看护父进程
│  ├─ live_results.py       # 主进程 → 脚本进程的识别结果通道 + detect API
│  └─ notify.py             # 微信告警：界面模拟 + 企业微信 webhook
├─ examples/
│  ├─ demo_auto_flow.py     # 示例 A：完整真实自动化流程
│  ├─ demo_read_state.py    # 示例 B：读取状态驱动一次真实注入
│  ├─ demo_click_detection.py # 示例 C：识别到类别后点击其屏幕中心
│  ├─ demo_wechat_alert.py  # 示例 D：识别超时/目标消失时发微信告警
│  └─ demo_region_color.py  # 示例 E：读子区域颜色并据此点击
├─ train/                   # 自定义训练（见第 10 节）
│  ├─ dataset/              # 数据集脚手架 images|labels / {train,val}
│  ├─ data.yaml             # data.yaml 模板
│  ├─ make_data_yaml.py     # 按类别名生成 data.yaml
│  └─ train.py              # 从 yolov8n.pt 微调
├─ tools/
│  └─ check_dataset.py      # 训练前数据集体检
├─ models/                  # yolov8n.pt；训练产物也放这里（见 10.5）
└─ .venv/                   # 可选的本地虚拟环境（run.bat 会自动使用）
```

---

## 2. 环境准备

要求：**Windows 10/11 + Python 3.10 以上**（本机实测 Python 3.13.2 + PySide6 6.12.0 + ultralytics + torch CPU）。

推荐在交付目录里建一个独立虚拟环境，避免污染系统 Python：

```bat
cd /d <本目录>
python -m venv .venv
.venv\Scripts\python.exe -m pip install -U pip
.venv\Scripts\python.exe -m pip install -r requirements.txt
```

国内网络建议加镜像（实测清华源可用，官方源会 read timeout）：

```bat
.venv\Scripts\python.exe -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
```

关于 torch：Windows 上 PyPI 的 `torch` 就是 **CPU 版本**，不需要额外指定 CUDA 源。若要固定 CPU 版，可单独执行：

```bat
.venv\Scripts\python.exe -m pip install torch --index-url https://download.pytorch.org/whl/cpu
```

依赖说明：

| 包 | 用途 | 缺失时的表现 |
|---|---|---|
| PySide6 | 界面 | 程序无法启动，控制台提示安装命令 |
| mss | 屏幕抓取 | 界面可启动，框选后抓取报错提示 |
| pynput | 键鼠状态监听 | 界面可启动，脚本无法读取键鼠状态（注入仍可用） |
| ultralytics + torch | YOLO 推理 | 界面照常启动，点「识别」时弹出说明 |
| numpy / opencv-python | 图像处理 | ultralytics 依赖，通常随其安装 |

---

## 3. 启动

```bat
run.bat
```

或：

```bat
.venv\Scripts\python.exe main.py
```

`run.bat` 会依次尝试 `./.venv`、`../work/.venv`、`../.venv`、系统 `python`。

**双击运行与日志**：`run.bat` 是纯 ASCII + CRLF 保存的（cmd 用系统代码页解析 .bat，
UTF-8 中文会把命令截断，这是之前「双击一闪而过/报 `'exe"' 不是内部命令」的原因）。
它会先 `cd /d "%~dp0"` 切到脚本所在目录，因此从桌面快捷方式、任意工作目录、含中文或
空格的路径启动都可以；启动输出追加到 `outputs\logs\launcher.log`。失败时（找不到
Python、缺少 PySide6、程序非 0 退出）会把具体原因和日志最后 40 行打印出来并 `pause`，
窗口不会自动消失；正常退出则直接结束。

**没有模型也能启动**：界面、框选、预览、坐标显示、脚本功能都正常。自动识别需要模型：
未加载模型时底部提示「实时识别未启动：未加载模型」，手动点「识别当前画面」会给出引导弹窗。

**打包成 EXE**：双击 `build\build.bat`（或运行 `work\.venv\Scripts\python.exe build\build_exe.py`）
构建文件夹版，产物在 `dist\YoloScreenDetector\`，双击其中的 `YoloScreenDetector.exe` 即可。
模型放在 exe 旁边的 `models\` 会优先生效。完整步骤、资源约定和常见问题见 `build\README.md`。

---

## 4. 使用说明

### 4.1 选择屏幕区域（单击定位）

1. 点「选择屏幕区域」，主窗口自动隐藏，全屏出现半透明遮罩，鼠标处会跟随显示将要生成的框；
2. **在屏幕上单击一下**：点击处就是外层区域左上角，直接生成 **1366×768**（物理像素），
   不用拖拽；`Esc` 取消；
3. 靠近屏幕右/下边缘时整个框会**自动内移**，保持 1366×768、绝不越界；显示器本身
   小于 1366×768 时才按可用空间缩小（并写日志）；
4. 需要自定义大小时，仍可**按住左键拖动**（超过 6px 才按拖动处理），松开确认；
5. 选好后自动开始刷新预览，并显示区域坐标（物理像素）；三块子区域按新外层区域
   自动重算并覆盖。
4. **画子区域**：在左侧预览画面上按住鼠标左键拖出一块子区域（拖动内部移动、
   拖边角缩放、右键或「清除子区域」按钮清除）。子区域以「相对外层左上角」的
   画面内坐标存储，界面会同时显示它的屏幕绝对坐标；外层重新框选时按比例同步，
   不会错位。脚本读的是这块子区域（见 5.8）。

- **刷新频率**：固定 5 帧/秒（内部默认值，界面不再提供调节项）；
- **实时刷新预览**：取消勾选即停止刷新，保留最后一帧；
- **冻结当前画面**：勾选后停止刷新，但当前帧保留，可用于对静止画面反复识别。

> 框选时主窗口会先隐藏 250ms，避免把自己的界面截进去。

### 4.2 上传图片

- 点「打开本地图片…」，或
- 直接把 `png / jpg / jpeg / bmp` 文件**拖进窗口**（拖入 `.py` 则会被当作脚本加载）。

图片会替换掉区域画面，作为识别输入。

### 4.3 选择模型并识别

1. 点「选择模型…」指定本地 `.pt` / `.onnx`（也可点「默认」使用 `models/yolov8n.pt`）；
2. **置信度阈值**（0.25）与 **IoU 阈值**（0.45）使用内部默认值，界面不再提供调节项；
3. **自动识别（实时）默认勾选**：框选区域且模型已加载后自动开始持续识别，不用再点按钮；
   同一时刻只跑一个推理请求，上一帧没算完不会排队堆积，按固定 5 帧/秒驱动。
   取消勾选即停止自动识别，回到「识别当前画面」按需识别；图片模式下不自动轮询。
   区域清除、窗口最小化、程序退出时都会停止识别，不做无意义空转。
   推理在独立线程里跑，`OMP_WAIT_POLICY=PASSIVE` 让 torch 空闲线程不空转：
   本机实测 1060×841 区域、5 帧/秒时推理约 130~150 ms/帧，进程 CPU 约 40%
   （不开该选项时同样帧率下 CPU 可达 300%+），界面操作不受影响。

首次选择某个模型时会在后台线程加载；加载完成后状态栏显示「已加载 … · 设备 CPU」。识别结果：

- 画面叠加彩色矩形框 + `类别 置信度` 标签；
- 左下角图例：颜色 ↔ 类别 ↔ 数量；
- 右侧「检测统计」表：类别 / 数量 / 最高置信度；
- 底部汇总：`检测到 N 个目标：类别×数量 …` 或 `未检测到目标`，并带 `实时/按需`、CPU 推理耗时与帧号；
  无目标时会清空上一帧的框，预览不闪烁、不残留。

**颜色稳定性**：颜色由类别 id 通过黄金分割色相散列生成，同一类别在任何一次运行、任何一张图里颜色都一致。

想识别内置模型不认识的目标，可以自己训练一个模型替换/补充 `yolov8n.pt`，见第 10 节。

### 4.4 离线放置模型

**本交付已附带 `models/yolov8n.pt`（约 6.5 MB，COCO 80 类）**，开箱即可识别，无需联网。若需更换模型：

`ultralytics` 在模型路径不存在时会尝试联网下载（`yolov8n.pt` 约 6 MB）。网络不可用时：

1. 在能联网的机器上下载 `yolov8n.pt`（官方发布地址或任意 YOLOv8/v11 权重）；
2. 放到 `outputs/models/yolov8n.pt`；
3. 重启程序，点「默认」即可自动选中；或者用「选择模型…」直接指向该文件；
4. 也支持 Ultralytics 导出的 `.onnx`（同样用「选择模型…」选中）。

程序启动时不会自动下载任何东西，也不会因为缺模型而崩溃。

### 4.5 鼠标坐标显示

窗口左下方固定显示两行（30ms 刷新，约 33Hz，直接调用 `GetCursorPos`，不做全局钩子，几乎不占 CPU）：

```
绝对坐标   X  1234   Y   567
区域内     X   234   Y   167   ✓ 在区域内
```

- **绝对坐标**：屏幕坐标系（虚拟桌面，物理像素），原点为主屏左上角，多显示器时副屏为负值或更大的值；
- **区域内坐标**：鼠标位置减去识别区域左上角。用于在脚本里换算成检测框内的相对位置，例如「点击识别区域里第 (234,167) 像素处」= `ms.click_at(region_x + 234, region_y + 167)`。

### 4.6 加载 / 运行脚本

1. 点「加载 .py 脚本…」选择脚本（或把 `.py` 拖进窗口）；
2. 阅读红色风险提示，勾选「我已知悉风险…」——**不勾选无法运行**；
3. 点「运行」才会真正执行；加载本身不会执行任何代码；
   - 也可以**全局按 F11 启动**（不需要窗口获得焦点，游戏在前台时也能用）；
   - 已在运行或未勾选风险确认时按 F11 只记日志、不会重复启动（没有暂停/继续语义）；
4. 停止方式（进程级强制终止，详见 5.5）：
   - 点「停止」；
   - 全局按 **F12** 急停（不需要窗口获得焦点）；
5. 日志区显示脚本输出、异常堆栈与停止原因。

> F11 / F12 由**主程序**的全局键鼠监听（pynput）识别，只监听不拦截，按键仍会传给前台游戏。
> 启动后日志会出现「[监听] 全局热键已就绪」，状态栏显示「键鼠监听：正常（F11 启动 / F12 急停）」；
> 若监听失败，日志会写「[监听] 键鼠全局监听启动失败…」且这两个热键都不可用，只能用界面按钮。
> 脚本子进程里另有一条「[host] 键鼠监听不可用」日志，那是给脚本 `input_state` 用的**第二套**监听，
> 它失败不影响 F11 / F12。

**异常隔离**：脚本运行在**独立子进程**（`python -u -m app.script_host`）里，脚本崩溃、`sys.exit()` 或语法错误只会在日志区打印，不影响界面、识别与键鼠监听。停止是**进程级强制终止**：主进程先按系统真实按键状态补发释放，再 `terminate()` 子进程，2 秒内未退出则 `kill()`。因此 `time.sleep`、`ctypes` 系统调用、`Event.wait`、`pyautogui`/`pynput` 阻塞 API、`while True: pass`、甚至 `except BaseException: pass` 都无法阻止停止。停止调用本身是**非阻塞**的（实测 1~5 ms 返回），界面不会卡死；停止后可立即再次运行，无需重启程序。

**按键补释放**：停止前和终止后各做一次释放——先按键鼠监听得到的"当前真实按下"状态补发，再直接扫描系统按键状态（`GetAsyncKeyState`）兜底，因此脚本自己注入的、第三方库（pyautogui / pynput）注入的、以及拖拽到一半被打断的鼠标键都会被抬起。

**父进程看护**：子进程会 `OpenProcess` 等待主程序句柄；主程序崩溃或被任务管理器强杀时，子进程立即自行补发释放并退出。

---

## 5. 脚本 API 参考

脚本运行时可直接使用以下名字（无需 import）：

| 名字 | 说明 |
|---|---|
| `ms` | 鼠标注入 |
| `kb` | 键盘注入 |
| `input_state` | 键鼠状态读取（辅助） |
| `detect` | 读取最新识别结果（类别 / 置信度 / 两套坐标） |
| `region` | 读取**子区域**坐标 / 抓图 / 取色（见 5.8） |
| `wechat` | 发送微信告警（界面模拟，或企业微信群机器人 webhook） |
| `api` | 上面几者的容器 + `sleep` / `log` / `check_stop` |
| `sleep(seconds)` | 普通 sleep（停止由终止进程保证，不依赖脚本配合） |
| `log(...)` | 输出到程序日志区 |
| `ScriptStopped` | 兼容保留；停止时进程被直接终止，不会再抛出该异常 |

> 脚本按**顺序执行**，`__name__` 是 `"__user_script__"`，不要写 `if __name__ == "__main__":`。

### 5.1 坐标约定

- 单位：**物理像素**（不是 Qt 逻辑像素；Windows 缩放下 125% 时逻辑坐标 × 1.25 = 物理坐标）。
- 原点：**主显示器左上角 (0, 0)**，向右 X 增大，向下 Y 增大。
- 绝对移动 `ms.move_to(x, y)` 使用该坐标系（内部换算成虚拟桌面归一化坐标，多显示器也正确）。
- 相对移动 `ms.move(dx, dy)` 以当前光标为基准。
- 识别区域左上角可用程序里显示的「区域：x=…, y=…」；区域内坐标 = 绝对坐标 − 区域原点。
- 框选后还可以在预览图上拖出**子区域**，脚本用 `region` 读它（相对外层的画面内坐标 + 换算好的屏幕绝对坐标），见 5.8。

### 5.2 鼠标 `ms`

| 方法 | 说明 |
|---|---|
| `ms.position()` | 当前光标绝对坐标 `(x, y)` |
| `ms.move_to(x, y)` | 绝对移动到 `(x, y)`，精确到像素 |
| `ms.move(dx, dy)` | 相对移动。注意：Windows 指针加速度会生效，实际位移可能略大于 `dx,dy`（与真人移动鼠标一致）；需要精确落点时请用 `move_to` |
| `ms.down(button="left")` | 按下（`left` / `right` / `middle` / `x1` / `x2`） |
| `ms.up(button="left")` | 释放 |
| `ms.click(button="left", count=1, interval=0.05)` | 单击 / 多次单击 |
| `ms.double_click(button="left")` | 双击 |
| `ms.scroll(clicks, horizontal=False)` | 滚轮，`clicks>0` 向上（或向左），负数向下；1 格 = 120 单位 |
| `ms.drag_to(x, y, button="left", duration=0.2)` | 按住拖到绝对坐标后释放 |

### 5.3 键盘 `kb`

| 方法 | 说明 |
|---|---|
| `kb.down(key)` / `kb.up(key)` | 单键按下 / 释放 |
| `kb.press(*keys)` / `kb.release(*keys)` | 批量按下 / 释放 |
| `kb.tap(key, times=1, interval=0.05)` | 点按 |
| `kb.hotkey("ctrl", "c")` | 组合键（顺序按下，逆序释放，`finally` 中保证释放） |
| `kb.type_text("中文 English 123", interval=0.01)` | Unicode 文本输入，不受键盘布局影响，支持中文与 emoji |

**键名**：`a`~`z`、`0`~`9`、`f1`~`f24`、`ctrl`/`alt`/`shift`/`win`、
`enter`/`return`、`tab`、`space`、`esc`、`backspace`、`delete`、`insert`、
`home`/`end`/`pageup`/`pagedown`、`up`/`down`/`left`/`right`、
`caps_lock`、`num_lock`、`scroll_lock`、`print_screen`、
以及 `-` `=` `[` `]` `\` `;` `'` `,` `.` `/` `` ` ``。

### 5.4 状态读取 `input_state`（辅助）

| 属性 / 方法 | 说明 |
|---|---|
| `input_state.mouse_position` | 鼠标绝对坐标 |
| `input_state.keys_down` | 当前按下的键名列表 |
| `input_state.mouse_buttons_down` | 当前按下的鼠标键 |
| `input_state.is_down("ctrl")` | 某键是否按下 |
| `input_state.is_mouse_down("left")` | 某鼠标键是否按下 |
| `input_state.poll_events(n=200)` | 取走事件队列（`key_down` / `key_up` / `mouse_down` / `mouse_up` / `scroll`），含 `time` 时间戳 |
| `input_state.wait_for_key(key=None, timeout=10)` | 阻塞等待按键，返回键名或 `None` |
| `input_state.wait_for_click(button=None, timeout=10)` | 阻塞等待鼠标按下，返回事件 dict |

> 状态是全局的（包含物理输入与脚本自己注入的输入）。脚本启动时会清空历史事件，避免误读。

### 5.5 停止语义

停止不靠脚本配合，而是**终止整个脚本进程**（实测数据见第 9 节）：

1. 点「停止」或全局按 **F12**（不需要窗口焦点）；
2. 主进程立即按系统真实按键状态补发 `KEYUP` / `MOUSEUP`（含拖拽中按住的左键）；
3. 对子进程 `terminate()`；2 秒内未退出则 `kill()`；
4. 终止后再补发一次释放，清理"刚好在被杀前按下"的键；
5. 回调触发 → 按钮恢复可用，可直接再次运行。

因此：

- `sleep()` 就是普通 `time.sleep`，停不下来也没关系，进程会被杀；
- `while True: pass`、无任何可命中行的死循环、`ctypes` 阻塞调用、`Event.wait()`、`pyautogui`/`pynput` 阻塞 API 都一样，停止耗时与脚本内容无关（实测约 20~30 ms 结束）；
- `except BaseException: pass` 不再能让脚本"钉死"，因为终止发生在操作系统层；
- `api.stop_requested()` 恒为 `False`、`api.check_stop()` 是空操作，仅作兼容保留，**不要**再用它们判断是否停止；
- 代价：脚本自己的 `finally`/`atexit` 不会执行（进程被直接终止），键鼠释放由主进程代为完成。

### 5.6 识别结果 `detect`

脚本运行在独立进程里，拿不到界面的内存对象，所以主程序会在**每次识别完成后**把结果原子写入
`%TEMP%\ysd_latest_detection.json`（先写 `.tmp` 再 `os.replace`，不会读到半个文件）。
脚本侧的 `detect` 对象由一个后台线程每 10 ms 检查该文件，始终保留**最新一帧**的结果。

| 方法 | 说明 |
|---|---|
| `detect.latest(max_age_ms=None)` | 返回最新快照 `Snapshot`；`max_age_ms` 用于丢弃过期结果 |
| `detect.best(cls=None, min_conf=0.0, max_age_ms=2000)` | 置信度最高的一个 `Detection`，`cls` 可写类别名或 id，也可传 list |
| `detect.wait_for(cls=None, min_conf=0.0, timeout=10, max_age_ms=2000)` | 阻塞等待目标出现，超时返回 `None`；停止/急停直接终止进程，不会卡住 |
| `detect.all(cls=None, min_conf=0.0, max_age_ms=2000)` | **按类别一次拿全部目标**，返回 `list[Detection]`（按置信度降序）；空列表 = 本帧没有该类目标 |
| `detect.filter(snap, cls=None, min_conf=0.0)` | 过滤一个快照里的结果 |
| `detect.latest()` 返回的 `Snapshot` | 快照字段：`seq`（帧序号）、`ts`（识别时间戳）、`age_ms`（距今毫秒）、`source`（`screen`/`image`）、`region`、`image_size`、`infer_ms`、`detections` |

> 自动识别每完成一帧就更新一次快照，所以脚本读到的 `seq` 会持续递增、`age_ms` 稳定在帧间隔量级；
> 无目标时是"新的空结果 + 新时间戳"，不会复用上一帧的旧坐标。

**每个检测项 `Detection` 的字段与坐标**（全部物理像素，与抓取图 1:1）：

| 字段 | 含义 |
|---|---|
| `cls_id` / `name` / `conf` | 类别 id、类别名、置信度 |
| `xyxy` / `x1..y2` | **画面内坐标**：原点 = 识别区域左上角（图片模式 = 图片左上角） |
| `center` / `cx` / `cy` | 画面内中心点 |
| `screen_xyxy` / `screen_center` | **屏幕绝对坐标**（区域原点 + 画面坐标），可直接给 `ms.move_to` / `ms.click` |
| `screen_valid` | 是否有真实屏幕位置：屏幕模式为 `True`，图片模式为 `False` |
| `width` / `height` | 检测框的宽高（画面像素） |
| `region_size` | 识别区域（或图片）的宽高 `(w, h)`，用于相对位置计算 |
| `rel_center` | 中心点相对画面的位置 `(cx/w, cy/h)`，0~1 |
| `as_dict()` | 一次导出上述全部字段，方便打印或 json 化 |
| `seq` / `ts` / `age_ms` | 这条结果属于哪一帧、什么时候识别的、现在多旧 |

**用哪套坐标：**

- 要在真实屏幕上点击/移动 → 用 `screen_center`（并确认 `screen_valid`）；
- 要在抓取图里裁剪、比较两个目标的相对位置、换算成区域百分比 → 用 `xyxy` / `center`；
- 图片模式没有屏幕偏移，`screen_*` 会退回画面坐标，**不要**拿它去点真实屏幕。

**结果会比画面旧，怎么处理：**

- 屏幕模式靠「自动识别」不断产生新帧（默认 5 帧/秒），正常 `age_ms` 在 100~300 ms；
- `detect.best()` / `wait_for()` 默认只接受 2 秒内的结果，避免拿很久以前的框去点击；
- 需要更严格就用 `max_age_ms=500`；需要看某一帧的全部结果就用 `detect.latest()` 并自己读 `seq` / `age_ms`；
- 图片模式画面不会变，结果长期有效，不受 `max_age_ms` 限制。

```python
det = detect.wait_for("cup", min_conf=0.4, timeout=10)
if det:
    log(f"{det.name} {det.conf:.2f} 区域中心=({det.cx:.0f},{det.cy:.0f}) 屏幕中心={det.screen_center}")
    ms.move_to(*det.screen_center)
    ms.click()
```

**检测帧与区域坐标不同步怎么办**：检测走结果文件，子区域走区域文件，两条通道各自
更新时间，一次读取里两者可能差一帧。要一起用（例如先确认目标在子区域内再点）时：

```python
version = region.state()["version"]       # 1. 记下当前区域版本
snap = detect.latest(max_age_ms=500)      # 2. 读检测结果
if snap and region.state()["version"] == version:   # 3. 版本没变才一起用
    ...                                   #    否则丢弃这一轮，下一帧再读
```

完整演示见 `examples/demo_click_detection.py`（等待+点击）与
`examples/demo_live_coords.py`（持续打印每帧全部坐标、按类别 `detect.all("me")`、
说明三套坐标差异与读取开销）。

### 5.7 微信告警 `wechat`

脚本遇到意外（识别超时、目标消失、数值越界…）时，可以一行发出微信消息：

```python
wechat.send("目标 'cup' 已消失 5s", to="文件传输助手")   # 有 webhook 走 webhook，否则走界面模拟
```

| 方法 | 说明 |
|---|---|
| `wechat.send(text, to="文件传输助手", timeout=20, webhook=None)` | 发送文本，返回结果 dict；失败抛 `NotifyError`（含原因与排查建议） |
| `wechat.send_text(...)` | 与 `send` 相同 |
| `wechat.send_file(path, ...)` | **本版本不支持**，会抛 `NotifyError` 并说明只支持文本 |
| `wechat.webhook_configured()` | 当前生效的 webhook 地址（空串表示未配置） |

返回示例：

```python
{"channel": "ui", "target": "文件传输助手", "elapsed_ms": 3105,
 "delivered": "unknown", "clipboard_restored": True,
 "ui_reset": True, "steps": ["打开搜索框", "粘贴联系人名", "回车进入会话",
                             "关闭搜索框", "粘贴消息正文", "回车发送"]}
{"channel": "webhook", "target": "运维群", "elapsed_ms": 312, "delivered": True}
```

**两条通道，同一行调用二选一：**

1. **企业微信群机器人 webhook（推荐，稳定）**：官方 HTTP 接口，不受界面影响。
   配置优先级：调用时传 `webhook=` > 环境变量 `YSD_WECHAT_WEBHOOK` > `wechat_webhook.txt`
   第一行（非 `#` 开头）：源码运行放 `outputs/`，打包后放 **exe 同目录**
   （也会向上找 `outputs/` 与 `_internal`）。找不到时日志会打出尝试过的路径，
   不再静默跳过。参考 `wechat_webhook.txt.example`。
   **只要配了 webhook 就完全不会碰微信界面**，因此不会出现"发告警把微信搞卡"的问题；
   长期使用建议把它作为默认通道。
2. **微信桌面端界面模拟**：未配置 webhook 时使用。流程是
   找窗口 → 启动/唤醒 → 检查窗口是否响应 → 校验前台 → 备份剪贴板 → `Ctrl+F` 搜索联系人
   → 粘贴联系人名 → `Enter` → `Esc` 关掉可能还开着的搜索框 → 粘贴正文 → `Enter`
   → 收尾再 `Esc` 两次并恢复原剪贴板。使用剪贴板而不是逐字键入，避免输入法干扰。

**防卡死加固（本版本新增）：**

- 每次注入前用 `IsHungAppWindow` + `SendMessageTimeout(WM_NULL)` 探测窗口是否响应；
  无响应立即抛错返回，**不会**再往已经卡住的窗口里塞按键；
- 收尾（含异常路径）统一按 `Esc` 关闭搜索框、清掉搜索词，把焦点还给会话列表；
  如果前台已经不是微信或窗口无响应，会跳过 `Esc`，避免把 `Esc` 打到别的程序；
- 进程内**单实例串行**，两次发送不交叠；两次界面发送之间至少间隔 2 秒；
- 每一步都有步骤名与总时限，失败信息会写明"卡在哪一步"；
- `Ctrl` / `Alt` / `Shift` 在 `finally` 里显式抬起，不依赖 `hotkey` 内部释放；
- 枚举窗口标题改用带超时的 `SendMessageTimeout`，微信无响应时不会把脚本一起卡住；
- 找不到窗口但微信进程仍在运行时不再启动新实例，避免叠加第二个微信。

**前提条件（界面模拟）：**

- 微信桌面版已安装且**已登录**（支持微信 3.x 的 `WeChatMainWndForPC*` 与微信 4.x / Weixin 的
  `Qt51514QWindowIcon` + 标题「微信」）；未登录会明确报「停在扫码登录页」；
- 与程序在**同一 Windows 会话/桌面**，不要锁屏或切到别的虚拟桌面；
- 微信窗口不能被其它置顶窗口**完全遮住**：程序会尝试 `ShowWindow` + `SetForegroundWindow`
  把它带到前台（含从托盘唤醒），仍失败会抛错而不是硬发；
- 发送期间不要同时操作鼠标键盘——注入是全局的，会互相干扰；
- 只支持文本；图片/文件需要企业微信 webhook（其支持 image/file 类型）或手动发送。

**常见失败原因与排查：**

| 报错 | 原因 | 处理 |
|---|---|---|
| 没有找到微信窗口，也没有…找到 WeChat.exe | 未安装 / 绿色版未注册 | 手动打开微信并登录后重试 |
| 微信进程正在运行，但找不到可操作的主窗口 | 界面已卡死 / 托盘状态下枚举失败 | 先手动确认微信能操作；彻底无响应就在任务管理器结束微信后重开 |
| 微信窗口无响应（IsHungAppWindow=…） | 微信 UI 进程正忙/已卡死 | 等它恢复或重启微信；本模块不会继续注入按键 |
| 另一次微信界面发送还没结束 | 上一次发送仍在进行 | 稍后重试；告警不要高频连发 |
| 微信停在扫码登录页 | 未登录 | 先完成登录 |
| 微信已启动但没等到主窗口 | 启动慢 / 卡在登录 | 等几秒或手动打开主界面 |
| 微信窗口无法切到前台 | 被置顶窗口遮挡 / 前台锁 | 手动点一下微信，保持完整可见 |
| 微信窗口消失已中止（卡在「…」） | 发送过程中微信被关闭 | 重新打开微信后重试 |
| 超时：微信不在前台，输入可能打到别的窗口，已中止 | 有程序抢焦点 | 关闭抢焦点的程序后重试 |
| webhook 返回 HTTP 4xx / errcode=93000 | key 失效、机器人被移出群、群解散 | 重新生成机器人 webhook |
| webhook 请求失败: URLError | 断网 / 代理 / 地址不完整 | 检查网络与完整 URL |

> **这是界面模拟，不是官方接口。** 微信更新界面、改快捷键或改版搜索框都可能导致失效；
> 而且微信界面不返回任何可读的发送结果，本模块的成功只代表"按键与粘贴都执行了"，
> **无法证明对方真的收到**（`delivered` 返回 `"unknown"`）。关键告警请优先配置 webhook。
> 失败会抛 `NotifyError` 并带原因，不会静默失败；整体受 `timeout` 约束，
> 发送在脚本子进程里执行，停止/急停（F12）会直接终止进程。

完整演示见 `examples/demo_wechat_alert.py`。

### 5.8 子区域 `region`（区域坐标 / 抓图 / 取色）

**两级区域**：先在屏幕上框选**外层识别区域**（第 4.1 节），再在左侧预览画面上
按住鼠标左键拖出一块**子区域**（拖动内部可移动、拖边角可缩放、右键清除）。
脚本的 `region` 默认读的就是这块子区域。

| 方法 / 属性 | 说明 |
|---|---|
| `region.snapshot()` / `region.info()` / `region.sub()` | 最新子区域信息 `RegionInfo`；**未绘制子区域时抛 `RegionError`，不会退化成外层区域** |
| `region.outer()` | 外层识别区域信息（同样带 `version`） |
| `region.capture()` / `region.capture_with_info()` | 抓取子区域**调用那一刻**的画面，返回 BGR `ndarray(h, w, 3)` |
| `region.capture_outer()` | 抓取外层区域当前画面 |
| `region.pixel(x, y, local=False)` | 取单点颜色，返回 `(B, G, R)`；`local=False` 用屏幕绝对坐标，`True` 用子区域内像素下标 |
| `region.pixel_rgb(...)` | 同上，返回 `(R, G, B)` |
| `region.mean_color()` | 子区域平均颜色 `(B, G, R)` |
| `region.color_ratio(color, tol=30)` | 与 `color`（BGR）各通道差 ≤ `tol` 的像素占比（0~1） |
| `region.contains(x, y)` | 屏幕绝对坐标点是否落在子区域内 |
| `region.is_set()` / `region.has_sub()` | 子区域是否已绘制（不抛异常） |
| `region.outer_is_set()` | 外层区域是否已框选（不抛异常） |
| `region.version` / `region.changed_since(v)` | 区域版本号；外层/子区域任何变化都会 +1 |
| `region.state()` | **不抛异常的状态快照**：`ok`/`state`/`version`/`updated_at`/`info`/`message`；不可用时 `info` 恒为 `None`，不会返回旧坐标 |
| `region.wait_for_change(version=None, timeout=10, want=None)` | **阻塞等待**子区域被移动/缩放/清除/最小化，不用 `while + sleep`；`want="ok"`/`"gone"` 可只等出现/消失；超时返回 `timeout=True`，停止/F12 直接终止进程 |

`RegionInfo` 字段：

| 字段 | 含义 |
|---|---|
| `x, y, w, h` | 子区域的**屏幕绝对坐标**（物理像素），可直接给 `ms.move_to` / `ms.click` |
| `local_x, local_y` | 子区域相对**外层左上角**的画面内坐标（也是抓图数组的下标原点） |
| `local_rect` / `screen_rect` | 上面两组坐标的元组形式 |
| `right, bottom, center, area, age_ms` | 边界、中心、面积、距最后一次变更的毫秒数 |
| `contains(x, y)` / `to_local` / `to_screen` | 坐标判断与换算 |
| `version, updated_at, image_size, reason` | 版本、时间戳、画面尺寸、最近一次变更原因 |
| `as_dict()` | 一次导出上述全部字段（含 `center`/`local_rect`/`screen_rect`/`outer`/`sub_ratio`） |

**坐标约定（重要）**：

- 子区域**存储**用画面内坐标（相对外层左上角），所以外层重新框选、窗口缩放时
  按 `sub_ratio` 同步换算，不会用错位坐标；
- 脚本拿到的 `region.x / region.y` 已经是换算好的**屏幕绝对坐标**；
- 抓图下标 `(lx, ly)` 与屏幕坐标的关系：`screen = (region.x + lx, region.y + ly)`；
- 抓图是**调用那一刻**的实时屏幕画面（脚本进程用 mss 直接抓），与界面预览是否
  冻结、刷新频率无关；要"同一时刻的坐标 + 像素"，请先 `snapshot()` 再 `capture()`，
  两者在同一个版本内保证一致。

**错误语义**（都是明确的 `RegionError`，不会返回空数组）：

| 情况 | 报错 |
|---|---|
| 区域文件不存在 | `区域信息不可用：找不到 …`（程序没运行或版本过旧） |
| 未框选外层区域 | `当前没有识别区域：…` |
| 外层已框选但没画子区域 | `尚未绘制子区域：…不会退化为整个外层区域` |
| 子区域/区域被清除 | 同上，`reason` 会写明「子区域已清除」 |
| 程序窗口最小化 | `程序窗口已最小化，当前没有可用的识别区域` |
| 抓图失败（屏幕锁定/切换） | `抓取区域失败: …` |

**状态与等待变化**：

```python
st = region.state()            # 任意时刻都能读，不抛异常
if st["ok"]:
    info = st["info"]
    log(f"屏幕=({info.x},{info.y},{info.w},{info.h}) 中心={info.center} version={info.version}")
else:
    log(f"子区域不可用：{st['state']}（{st['message']}）")   # "no_sub"/"minimized"…

st = region.wait_for_change(version=st["version"], timeout=30)  # 阻塞等移动/缩放/清除
log("变化后 state=", st["state"], "version=", st["version"], "超时=", st["timeout"])
```

`state` 取值：`ok`（可用）/ `no_sub`（未绘制或被清除）/ `no_outer`（未框选外层）/
`minimized`（窗口最小化）/ `no_file`（程序没运行）/ `invalid`（尺寸异常）。
不可用时 `info=None`，脚本能据此区分"还在"与"没了"，不会读到旧坐标。

示例见 `examples/demo_region_color.py`（等待子区域 → 取色 → 点击中心）与
`examples/demo_region_watch.py`（持续打印坐标、拖动/缩放/清除时实时打印、阻塞等待变化）。

**实测记录**（本机 2560×1080，100% 与模拟 150% 缩放各跑一遍）：在屏幕上放一块
已知色块，拖拽出的子区域与色块重合；`region.x/y` 与界面显示一致，平均色
`(61,41,230)` 对真值 `(60,40,230)`，目标色占比 99.6%。与理论值最多差 1~2 px，
原因是拖拽时鼠标坐标是整数、预览缩放后 1 个控件像素约等于 0.8~1.2 个画面像素，
属于取整精度，不是坐标错位；150% 缩放下整体没有偏移（图片按物理像素抓取）。

---

## 6. 示例脚本

- `examples/demo_auto_flow.py`：**完整真实操作流程** —— 读鼠标位置 → 相对移动 → 绝对移回 → 单击 → 输入文本 → 回车 → `Ctrl+A` → `Delete` → 滚轮 → 拖拽 → 双击。触发键 `F9`。
  **使用前请先打开记事本/输入框并把光标停在里面**，然后回程序运行脚本，再切回记事本按 `F9`。
- `examples/demo_read_state.py`：轮询鼠标左键状态，检测到按下就真实注入一段文本（演示「读取状态 → 注入动作」）。
- `examples/demo_click_detection.py`：等待指定类别（默认 `cup`）出现，打印画面坐标与屏幕坐标，然后把鼠标移到 `screen_center` 并单击；需要在程序里先框选区域/导入图片并开启识别。
- `examples/demo_wechat_alert.py`：识别超时或目标连续消失时发微信告警；`TO` / `WEBHOOK` 在脚本开头改，其余用法见 5.7。
- `examples/demo_region_color.py`：**子区域取色示例** —— 等你在预览图上拖出子区域 → 读子区域平均色与目标色占比 → 达标后点击子区域中心。坐标体系写在脚本注释里，见 5.8。
- `examples/demo_follow_me.py`：**双目标 follow-me** —— 同一识别帧里取 `me` 和锚点 `T`，用左右方向键按住式闭环把 me 推到 T 的正上方，水平进入死区后按住 Z 攻击。要点：
  - 垂直只判定不驱动：`me` 底边 ≤ `T` 顶边 + `vertical_tolerance_px`（默认 100px）；不满足就松开 Z 和方向键、打印停机原因并结束脚本（`vertical_fail_frames` 默认 1，即立刻停，调大可吸收单帧抖动）。
  - **Monster 门控（默认开启）**：只有当前锚点 `T` 上方有 `monster` 才允许按 Z，移动阶段的随机点按同样受控。判据都取自同一帧快照：① monster 框与 T 框水平重叠 ≥ `monster_min_overlap_px`（默认 1px，即必须有重叠）；② monster 框底边 ≤ T 框顶边 + `monster_tolerance_px`（默认 60px，比 me 的 100px 略紧；想让两者一致就改成 100）。多个 monster 只要有一个同时满足就算，只对当前选中的那个 T 判定。
  - 没有满足的 monster 时只松 Z / 不再注入 Z，水平对齐、追 T、定时按键槽位、丢失告警全部照常，脚本不退出；有新识别帧就重新判定，「缺 monster」与「恢复」只在状态切换时各打一条日志（带 T 框、选中的 monster 框和没满足的条件），不刷屏。把 `require_monster` 改成 `False` 可完全关闭门控。参数都在文件头 `CONFIG`。
  - **为什么 Z 会在阈值边缘反复松按**：检测框每帧会飘几 px，水平误差在「释放阈值」（`deadband_px + z_release_extra_px`，默认 24px）附近来回穿越时，一帧超阈值就松、下一帧回死区又按。两个参数一起解决：
    - `smooth_frames`（默认 3）：`me` / `T` 的中心 x 与 monster 框取最近 N 帧中位数再判定；同一识别帧（seq 相同）只入窗一次，帧数不足时按已有帧算。只作用于 Z 的保持/释放和水平纠偏误差，**垂直停机与丢失告警仍用原始帧**，不会被拖慢。
    - `z_release_frames`（默认 2）：松开 Z 需连续 N 帧都满足「超出释放阈值 / monster 消失」，单帧抖动不改状态；达标当帧立即抬键，不再额外等待。
    - 取舍：调大两者更稳（更不容易误松），但横向误差真正变大时会晚 1~2 帧（约 0.1~0.2s）才松 Z；调小更灵敏，但抖动会重新导致松按。被抑制的抖动不打日志，只有真正按住/松开才各打一条（抬键日志带平滑误差和连续帧数）。
  - **松 Z 后不会停在 18~24px 的空档**：Z 没按住时没有「带内保持」可言，只要平滑偏差还在 `deadband_px`（18px）之外就继续纠偏，包括 18~24px 这一段；日志会是「松 Z 后偏差 +20px 仍在死区 18px 外，继续纠偏（不是新一轮闭环）」，只在该轮第一次提示一次。重新按住 Z 仍需偏差回到死区内（保留原来的滞回，不会刚松就按回去）。Z 按着时仍按 `recenter_px`（45px）的滞回决定要不要重开一轮，所以不会因为一两像素的漂移就频繁按键。
  - **微信告警默认关闭**：`CONFIG["notify_enabled"]` 默认 `False`。关着时丢目标只松 Z、按 `loss_policy` 照常等待，不调用 `wechat`、不发消息、没有任何同步阻塞，也不用填收件人；日志里不会出现「已发送微信提醒」。改成 `True` 才恢复原有告警（收件人 / 限频 / `loss_policy` / `loss_wait` 全部照旧）。代价：界面通道发送是**同步**的，典型阻塞 3~6 秒（最坏 20 秒），并且会把微信切到前台、发完不切回原窗口，之后注入的按键会打到微信而不是游戏——这会直接干扰 follow-me 的动作，所以默认关闭。

---

## 7. 已知限制

- 以管理员权限运行的窗口（如任务管理器、部分游戏）无法被普通权限进程注入，这是 Windows UIPI 限制，需要以管理员身份启动本程序。
- 全局键鼠监听只读取状态，不做拦截；某些带反作弊钩子的程序可能拦截注入。
- 脚本在独立子进程中执行，停止时直接终止进程：任何阻塞（`sleep` / C 扩展调用 / 死循环）都能立即打断；代价是脚本自身的 `finally` 不会执行，按键释放由主程序代劳。
- 屏幕抓取使用 mss（GDI），独占全屏的 3D 游戏/DirectX 全屏窗口可能抓到黑屏，建议用窗口化/无边框窗口模式。
- 高 DPI 混合缩放的多显示器环境，框选坐标取自 Win32 物理坐标，通常正确；如遇偏差可用「区域内坐标」核对。
- 微信告警的界面模拟通道依赖微信客户端版本与界面布局，微信更新或设置变化可能导致失效，且无法确认对方是否真的收到；关键告警请优先配置企业微信 webhook（见 5.7）。

---

## 8. 故障排查

| 现象 | 处理 |
|---|---|
| 启动提示缺少 PySide6 | `pip install -r requirements.txt`（加国内镜像） |
| 点识别提示"未安装 ultralytics" | 安装 ultralytics 与 torch（CPU 版即可），见第 2 节 |
| 点识别提示"模型文件不存在" | 按 4.4 放置本地模型，或用「选择模型…」重新指定 |
| 框选后画面全黑 | 目标窗口是独占全屏，改用窗口化；或检查是否被安全软件拦截 GDI 抓屏 |
| 键鼠监听不可用 | 缺少 pynput 或被安全软件拦截；注入功能仍可用 |
| 脚本无法点击管理员窗口 | 以管理员身份运行本程序 |
| 停止后按键还按着 | 本版本会在停止时扫描系统按键状态补发释放；若仍出现，请确认程序未被安全软件拦截 SendInput |

---

## 9. 停止 / 急停：根因与验证记录

### 9.1 旧实现为什么会"停不下来"

旧版本把脚本放在**线程**里，靠 `sys.settrace` + 停止标志做"协作式中断"：

| 失效现象 | 真实原因 |
|---|---|
| 点停止后脚本继续跑，但界面还能动 | 停止只是置标志位；脚本阻塞在 C 层调用时下一个字节码永远不会到来，`settrace` 没有机会抛异常 |
| 点停止后界面卡死 | `stop()` 在 GUI 线程 `join(timeout=3)`，每次卡住 3000ms |
| F12 无效 | F12 回调同样走 `stop()` → 同样卡在 join；且脚本若吞掉 `BaseException` 则永不结束 |
| 停止后必须重启程序 | 停止失败后 `running` 恒为 `True`，运行按钮永久禁用 |

线程方案还有一个死结：CPython 没有安全的"异步终止线程"能力——`PyThreadState_SetAsyncExc` 也要等 GIL 与下一条字节码，遇到 `time.sleep` / `ctypes` / 死循环同样无效。

### 9.2 修复方式

脚本改到**独立子进程**执行（`app/script_host.py`），停止 = `terminate()`，2 秒不退则 `kill()`。详见 5.5。

### 9.3 复现脚本与修复前后对比

复现脚本：`work/stop_bench.py before|after`（每个用例都在独立脚本里制造一种"卡死"）。

修复前（旧线程实现，`before`）：

| 用例 | stop() 耗时 | 从点停止到结束 | 左键残留 | 可再运行 |
|---|---|---|---|---|
| A 纯 Python 死循环 | 1 ms | 1 ms | 无 | 是 |
| B `time.sleep(60)` | 3008 ms（界面卡死） | >18000 ms（超时仍未停） | 无 | **否** |
| C `ctypes` Sleep(60000) | 3004 ms | >18000 ms | 无 | **否** |
| D `Event.wait()` | 3010 ms | >18000 ms | 无 | **否** |
| E 按住左键后 sleep 60 | 3007 ms | >18000 ms | 无（需手动补释放） | **否** |
| F `except BaseException: pass` | 3016 ms | >18060 ms | 无 | **否** |
| G 逐行可命中的循环 | 62 ms | 62 ms | 无 | 是 |

修复后（子进程强杀，`after`，多次运行结果一致）：

| 用例 | stop() 耗时 | 从点停止到结束 | 左键残留 | 按键残留 | 可再运行 |
|---|---|---|---|---|---|
| A 纯 Python 死循环 | 1 ms | 21 ms | 无 | 无 | 是 |
| B `time.sleep(60)` | 1 ms | 22 ms | 无 | 无 | 是 |
| C `ctypes` Sleep(60000) | 1 ms | 21 ms | 无 | 无 | 是 |
| D `Event.wait()` | 1~2 ms | 22 ms | 无 | 无 | 是 |
| E 按住左键后 sleep 60 | 3~6 ms | 26 ms | 无 | 无 | 是 |
| F `except BaseException: pass` | 3~4 ms | 24 ms | 无 | 无 | 是 |
| G 逐行可命中的循环 | 1~2 ms | 23 ms | 无 | 无 | 是 |
| J 按住 Shift 后 sleep 60 | 3 ms | 23 ms | 无 | 无 | 是 |
| H F12 全局急停（真实注入 F12） | 1 ms | 24 ms | 无 | 无 | 是 |

### 9.4 GUI 层验证

`work/gui_stop_test.py`（真实 `MainWindow` + 独立脚本进程，offscreen 渲染）：

- 点「停止」调用本身耗时 **2.7 ms**，期间事件循环无阻塞；
- 停止后 350ms 内事件循环正常跑满 35 个 10ms 心跳，界面无卡死；
- 停止后「运行」按钮立即恢复，**未重启程序**再次运行脚本可正常结束；
- 真实注入 F12 后 **21.4 ms** 脚本结束，日志出现「[急停] F12 触发…（2 ms）」；
- 所有用例停止后 `GetAsyncKeyState(VK_LBUTTON)` 与 `VK_SHIFT` 均为抬起状态。

### 9.5 微信告警验证记录（`work/test_wechat.py`，11/11 通过）

测试机：Windows 11 + 微信 4.x（Weixin，`D:\Weixin\Weixin.exe`，PID 24204），
微信主窗口 `class=Qt51514QWindowIcon`、`title=微信`、`898×648`，测试前处于**托盘隐藏**状态。

| 项目 | 结果 |
|---|---|
| 剪贴板写入 → 读回（中文 + emoji） | 通过，读回内容与写入一致 |
| 连续覆盖写、发送后恢复原剪贴板 | 通过，原内容 `程序中应加一个上传` 完整恢复 |
| 微信安装检测（注册表 + 常见目录） | 通过，找到 `D:\Weixin\Weixin.exe` |
| 主窗口枚举（隐藏/最小化到托盘也能找到） | 通过，1 个主窗口；登录页单独识别 |
| 窗口唤醒（隐藏 → 显示 → 前台） | 通过，`GetForegroundWindow()==hwnd`，`WindowFromPoint` 三个采样点都命中该窗口 |
| 真实界面发送（收件人：文件传输助手） | 已执行 2 次，无异常，单次 **3.1 s**，`clipboard_restored=True` |
| 发送后界面截图比对 | **无法完成**：微信 4.x 窗口为 GPU 合成，GDI 截屏（mss）与 `PrintWindow` 抓到的都是空白（mean≈254），像素差 0%，因此不能用截图证明消息已上屏 |
| 无微信窗口时的失败路径 | 通过，报「微信已启动但没等到主窗口…请确认已登录」等可执行提示 |
| webhook 成功路径（本地 HTTP server） | 通过，发出 `{"msgtype":"text","text":{"content":…}}`，`errcode=0` |
| webhook 失败路径（`errcode=93000`） | 通过，抛 `NotifyError`，带 errcode/errmsg 与排查建议 |
| 脚本命名空间暴露 `wechat` | 通过，`app.script_host` 子进程里可用，`send_file` 抛明确错误 |

> 说明：真实发送确实执行了「搜索联系人 → 粘贴 → 回车」这一整套注入，但微信界面不提供任何
> 可读回执，加上 4.x 的 GPU 渲染无法截屏取证，**不能断言消息一定送达**（接口本身也返回
> `delivered="unknown"`）。稳定通道请用企业微信 webhook。

---

## 10. 自定义训练与接入

内置 `yolov8n.pt` 只认识 COCO 80 类。要识别自己的目标（工牌、安全帽、特定零件、界面图标…），
用几十~几百张自己的图微调一个 YOLO 模型即可。整条链路都在本目录内，不依赖外部平台。

### 10.1 训练目录结构

```
train/
├─ dataset/                     # 标准 YOLO 检测数据集（已建好空目录）
│  ├─ images/train/  images/val/
│  └─ labels/train/  labels/val/
├─ data.yaml                    # 模板（含 path / train / val / names）
├─ make_data_yaml.py            # 按类别名生成 data.yaml
└─ train.py                     # 微调脚本
tools/
└─ check_dataset.py             # 训练前体检：格式 / 越界 / 类别编号 / 配对
```

训练产物默认写到 `train/runs/<name>/`：

```
train/runs/mydata/
├─ weights/best.pt              # 最佳权重 → 复制到 models/ 接入程序
├─ weights/last.pt              # 最后一轮（续训用 --resume）
├─ results.csv                  # 逐轮 box/cls/dfl loss 与 mAP
└─ *.png                        # 训练曲线、混淆矩阵、验证集预测图
```

### 10.2 标注格式与工具

**每张图片对应一个同名 `.txt`**（`rgb_001.jpg` ↔ `rgb_001.txt`），一行一个目标：

```
<class_id> <cx> <cy> <w> <h>
```

- `class_id`：类别编号，**从 0 开始**，与 `data.yaml` 里 `names` 的顺序一致；
- `cx cy`：**框中心点**，除以图片宽高后归一化到 0~1；
- `w h`：框宽高，同样除以图片宽高归一化到 0~1；
- 举例：320×320 图上有一个框 `(x1,y1,x2,y2)=(40,80,120,180)` →
  `cx=(40+120)/2/320=0.2500`、`cy=(80+180)/2/320=0.4063`、`w=80/320=0.2500`、`h=100/320=0.3125`；
- 没有目标的图片可以**不建 txt**（当作纯背景负样本），也可以建空 txt；
- 不要写 `x1 y1 x2 y2` 绝对坐标，不要写像素值——这是最常见的错误。

推荐标注工具：

| 工具 | 说明 |
|---|---|
| labelImg | 经典桌面工具，选 YOLO 格式导出；简单、离线 |
| X-AnyLabeling | labelImg 的增强版，支持 SAM 辅助分割/框选、批量转换，适合数据量大 |
| Roboflow | 在线标注 + 自动增强 + 直接导出 YOLO 格式；注意隐私与网络 |

**train/val 划分**：小数据集建议 **8:2**（几十张时 9:1 也行），val 至少 10~20 张且要覆盖所有类别；
划分按图片随机分，不要在 train/val 之间复制同一张图（会造成 mAP 虚高）。

**常见错误（`tools/check_dataset.py` 会逐条检查）：**

| 错误 | 后果 |
|---|---|
| 漏标（有目标没框） | 模型学会"忽略"该目标，召回率低 |
| 框越界 / 坐标 >1 或 <0 | ultralytics 会警告或裁掉，训练不稳定 |
| 宽高写成绝对值（如 80 100） | 归一化错误，框几乎覆盖全图 |
| 类别编号从 1 开始 / 与 names 顺序不一致 | 类别名张冠李戴 |
| 图片与 txt 不同名、没放在 labels 对应 split | 该图被当作背景，标签被忽略 |
| labels 里有多余的"孤儿" txt | 训练时被跳过，容易掩盖标注错误 |

### 10.3 生成 data.yaml 与数据体检

```bat
:: 按顺序给类别名（自动编号 0,1,...）
.venv\Scripts\python.exe train\make_data_yaml.py --classes red_box blue_dot
:: 指定编号 / 数据目录 / 输出位置
.venv\Scripts\python.exe train\make_data_yaml.py --classes 0:red_box 1:blue_dot ^
    --root D:\data\mydata --out D:\data\mydata\data.yaml
:: 训练前体检（有 ERROR 时返回码为 1）
.venv\Scripts\python.exe tools\check_dataset.py --data D:\data\mydata\data.yaml
```

生成的 yaml：

```yaml
path: D:/data/mydata
train: images/train
val: images/val
names:
  0: red_box
  1: blue_dot
```

### 10.4 训练

```bat
:: CPU 小数据集（推荐先用这组参数把流程跑通）
.venv\Scripts\python.exe train\train.py --data D:\data\mydata\data.yaml ^
    --epochs 40 --imgsz 320 --batch 4 --device cpu --workers 0 ^
    --name mydata --copy-to models\mydata_20261117.pt

:: 有 NVIDIA GPU
.venv\Scripts\python.exe train\train.py --data D:\data\mydata\data.yaml ^
    --epochs 100 --imgsz 640 --batch 16 --device 0
```

| 参数 | 默认 | 说明 |
|---|---|---|
| `--data` | `train/data.yaml` | 数据配置 |
| `--weights` | `models/yolov8n.pt` | 预训练权重，从这个开始微调 |
| `--epochs` | 50 | 训练轮数 |
| `--imgsz` | 640 | 输入尺寸；CPU 用 320~416 |
| `--batch` | 8 | CPU 用 2~8 |
| `--device` | 自动 | `cpu` / `0` / `0,1` |
| `--workers` | 2 | Windows 上建议 0~2 |
| `--patience` | 15 | 多少轮没提升早停，0 关闭 |
| `--project` / `--name` | `train/runs/train` | 输出位置 |
| `--copy-to` | 空 | 训练完把 best.pt 复制到该路径 |
| `--resume` | 关 | 从中断处续训 |

**CPU 训练建议与耗时**：类别少（1~3 类）、图片少（几十~几百张）时，`imgsz 320` + `batch 4`
+ `epochs 20~60` 足够；`--amp` 在 CPU 上无效（脚本会自动关掉）。
纯 CPU 训练大模型（yolov8s/m/l）会非常慢，不建议；本机实测数据见 10.6。

### 10.5 把训练产物接进程序

1. 训练完成后把 `best.pt` 复制到 `outputs/models/`（`--copy-to models\xxx.pt` 会自动做）；
2. **命名建议**：`<业务>_<日期>.pt`，例如 `helmet_20261117.pt`、`cup_20261117.pt`，
   避免覆盖 `yolov8n.pt`；
3. 打开程序 →「3 · 模型与识别」→「**选择模型…**」→ 选中该 `.pt`；
4. 状态栏显示「已加载 … · 设备 CPU」后即可识别；类别名、数量、图例、颜色全部来自新模型：
   - 类别名从模型自带元数据（`model.names`）读取，不需要在程序里另配；
   - 图例与框颜色按类别 id 自动生成，新类别开箱即用；
5. 点「默认」仍会优先选 `models/yolov8n.pt`（自定义模型不会抢默认）。

### 10.6 实测：造一个小数据集并真的训练一次

为了证明整条链路可用，在 `work/demo_dataset/` 造了一个 **2 类合成数据集**（不是真实业务数据）：
随机背景 + 干扰图形，贴上红色方块（`red_box`）和蓝色圆点（`blue_dot`），标注按绘制几何精确计算。

| 项目 | 数值 |
|---|---|
| train / val | 36 张 / 56 个框；12 张 / 16 个框 |
| 数据集体检 | 通过（格式、越界、类别编号、配对全部正常） |
| 训练参数 | `yolov8n.pt` 微调，`epochs 5`、`imgsz 320`、`batch 4`、`device cpu`、`workers 0` |
| **总耗时** | **5 轮共 61 秒**（0.017 小时，约 1.3 it/s，45 个 iteration） |
| box_loss | 0.8347 → 0.6501 → 0.9783 → 0.7903 → **0.5969** |
| cls_loss | 3.3021 → 2.1251 → 1.5262 → 1.5272 → **1.3900** |
| mAP50 / mAP50-95 | **0.906 / 0.820** |
| 最终 val | P 0.802，R 0.753；`red_box` mAP50 0.995，`blue_dot` 0.817 |
| 产物 | `best.pt` 6.5 MB → `outputs/models/demo_markers.pt` |

加载验证（`work/verify_custom_model.py`）：

- 加载耗时 **0.11 s**，模型自带类别元数据为 `{0: 'red_box', 1: 'blue_dot'}`，与训练时一致；
- 6 张 val 图、9 个标注类别 **全部识别到（9/9）**；
- 推理耗时（CPU）预热后 **58~70 ms/张**（320 输入）；
- 小数据 + 5 轮会出现同一目标重复框（低置信度 0.3~0.4），提高置信度阈值或增加数据/轮数即可改善。

界面链路验证（`work/gui_custom_model_test.py`，真实 `MainWindow` 离屏运行）：

- 加载 `demo_markers.pt` 后状态栏显示「模型：已加载 demo_markers.pt · 设备 CPU」；
- 统计表：`blue_dot 1 0.997`、`red_box 1 0.983`，汇总「共 2 个目标 · 2 类」；
- 图例自动生成两条：`blue_dot`（青蓝色）、`red_box`（红色），没有出现 COCO 的旧类别；
- 启动时「默认」仍选中 `yolov8n.pt`，自定义模型不会抢默认。

**耗时估算（本机 i7-1165G7，纯 CPU，320 输入，batch 4）**：约 **0.3~0.35 秒/图/轮**。
即 100 张 × 40 轮 ≈ 22 分钟；1000 张 × 100 轮 ≈ 9~10 小时。`imgsz 640` 约慢 3~4 倍，
yolov8s 约慢 3 倍、yolov8m 约慢 8 倍。数据量大时建议用 GPU，或先用 320 小图跑通再放大。

> 说明：`demo_markers.pt` 只用于演示训练与接入链路，不在业务上保证效果；真实使用请用自己的数据、
> 更多样本（每类 ≥100 张、覆盖不同光照/尺度/背景）训练。
