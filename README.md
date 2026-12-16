# mod_tsfile

MPEG-2 Transport Stream (TS) 修改工具，用于构造异常/边界测试流以检验播放器健壮性。支持修改 PTS/DTS 时间戳，以及丢包、重复包、空包替换、删除 PAT/PMT、按时间窗裁剪等操作，适用于 H.264 / H.265 等 TS 流。

## 特性

- 11 种 `func`：`add` `minus` `sin` `pulse` `mult` `cut` `loss` `repeate` `null` `pat_delete` `pmt_delete`
- 两种匹配模式：按媒体类型（`media`: `all`/`audio`/`video`/`others`）或直接按 PID（`pid`: `0..8191`，无需 PAT/PMT）
- 按时间窗（`start_sec`..`end_sec`，单位秒）精确控制生效范围
- 线程安全的日志与多任务并行处理；单个任务失败即中止全部并返回非 0
- 配置严格校验，错误信息明确
- 附 Python 配置生成器 `makejson.py` 与合成 TS 冒烟测试 `tests/smoke_test.py`

## 构建

Linux / MSYS2 / MinGW：

```bash
make            # 生成 ./mod_tsfile
make clean
make test       # 运行冒烟测试
```

Windows（无 g++ 时可用 MSVC）：

```bat
cl /nologo /std:c++14 /EHsc /W4 /I./include /Fe:mod_tsfile.exe src\main.cpp src\mod_ts_file.cpp src\parse_json.cpp src\common\Log.cpp src\common\Tool.cpp
```

## 使用

```bash
./mod_tsfile [options] <config.json>
#   -v, --verbose   输出 DEBUG 级别日志
#   -h, --help      查看帮助（不会创建 ./log）
```

- 成功退出码 `0`，任何失败退出码 `1`。
- 日志写入当前目录 `log/<YYYYMM>/`；致命错误同时输出到标准错误。

### 生成配置

```bash
# 默认 H.264 配置（31 个任务），不执行 ffmpeg
python makejson.py -c 264 -i input.ts -o output_264.json --skip-ffmpeg

# 执行 ffmpeg 烧录字幕（每个任务生成 <output>_subtitle.ts 作为输入）
python makejson.py -c 265 -i input.ts -o output_265.json

# 追加 loss/repeate 与 pat_delete/pmt_delete 任务族
python makejson.py -c 264 -i input.ts --with-loss --with-delete --skip-ffmpeg
```

`-i/--input` 必填且文件必须存在。`--skip-ffmpeg` 模式下 JSON 的 `input_file` 直接指向 `-i` 文件；否则指向 ffmpeg 生成的 `<output>_subtitle.ts`。生成器保证 `output_file` 唯一、`id` 从 0 连续。

### 配置格式

```json
{
  "task_array": [
    {
      "id": 0,
      "input_file": "input.ts",
      "output_file": "output_add_video.ts",
      "pattern": [
        { "start_sec": 30, "end_sec": 90, "media": "video", "func": "add", "pts_base": 180000 },
        { "start_sec": -1, "end_sec": 180, "media": "all", "func": "cut", "pts_base": 0 }
      ]
    }
  ]
}
```

字段说明：

| 字段 | 说明 |
|---|---|
| `start_sec` / `end_sec` | pattern 生效时间窗（秒）。`-1` 表示无该侧边界；`end_sec` 过期后该 pattern 被移除 |
| `media` | `all` / `audio` / `video` / `others`；给出 `pid` 时可省略 |
| `pid` | 直接匹配的 PID（`0..8191`），优先级高于 `media`；`pid: 0` 匹配 PAT，PMT PID 亦可 |
| `func` | 操作类型，见下表 |
| `pts_base` | 数值参数，含义随 `func` 变化 |

| `func` | `pts_base` 含义 |
|---|---|
| `add` / `minus` | PTS/DTS 偏移（tick，1 秒 = 90000） |
| `sin` / `pulse` | 正弦/交替偏移幅度（tick）；`sin` 直接把秒数当弧度 |
| `mult` | 倍率（小数，`(0, 100]`），如 `0.8`、`1.2` |
| `cut` | 仅保留 `[start_sec, end_sec)`；`start_sec` 之前的数据包被丢弃 |
| `loss` / `repeate` | 丢包/重复概率百分比 `0..100` |
| `null` | 替换为空包（PID `0x1FFF`）的概率百分比 `0..100`；0=不替换，100=全部替换 |
| `pat_delete` / `pmt_delete` | 忽略，仅需为数字（按 `media=all` 或 `pid` 匹配） |

PTS/DTS 计算按 33 位（模 2^33）回绕。

## 项目结构

```
src/main.cpp            入口、命令行、任务调度
src/mod_ts_file.cpp/.h  核心 TS 处理（PSI 重组、PAT/PMT、PTS/DTS、丢包/重复/空包、cut）
src/parse_json.cpp/.h   JSON 配置解析与校验
src/common/Log.cpp/.h   线程安全日志
src/common/Tool.cpp/.h  目录/时间等工具
include/rapidjson/      第三方 JSON 库
makejson.py             配置生成器
tests/smoke_test.py     冒烟测试（合成 TS）
```

## 测试

```bash
python tests/smoke_test.py ./mod_tsfile
# 或 make test
```

测试在临时目录内构造含 PAT/PMT/PES（PTS+DTS）的合成 TS，覆盖各 `func`、PID 模式、配置校验与边界情况。

更多开发约定见 [AGENTS.md](AGENTS.md)，修订记录见 [CHANGELOG.md](CHANGELOG.md)，审阅报告见 `docs/2026-12-15-代码审阅修订报告.md`。
