# 更新日志 (CHANGELOG)

## 2026-12-15

按 `docs/2026-12-15-代码审阅修订报告.md` 完成全面修订（P0/P1/P2）。

### 内存安全与并发（P0）

- `findPtsfromPes` 校验 PTS/DTS 的 5/10 字节是否落在包内，调用方与 `changePTS`/`changeDTS` 增加边界检查，修复越界读写
- pattern 过期删除统一改为 `erase` 返回迭代器并 `continue`，修复 4 处 erase 后继续使用已释放对象的 use-after-free
- 主线程等待从忙等改为 `sleep_for(10ms)`；`be_started_`/`be_success_`/`stop_requested_` 改为 `std::atomic`；任务失败立即中止其余任务
- `Stop()` 通过 `stop_requested_` 真正中断工作线程，以 `joinable()` 守卫；`Start()` 内捕获线程创建异常并重置状态
- 日志系统去递归、加互斥锁保护，`initLogLevel` 返回 `bool`，错误同时输出到 `stderr`，改用 `'\n'` 避免逐行刷盘

### TS 协议与配置语义（P1）

- PSI 按 PID 做跨包 section 重组，正确使用 `pointer_field`；PAT/PMT 校验 CRC、`current_next_indicator`、最小长度与描述符边界
- `afc == 0b10`（仅自适应区）包原样透传，不再进入载荷解析
- `repeate` 维护每 PID 的 CC 偏移，后续原始包 CC 持续递增（模 16）
- 新增 `has_start_pts_` 修复首包 PTS 为 0 时时间窗失效；PTS 33 位回绕统一用模运算（`2^33`）
- `cut` 支持 `start_sec`（丢弃之前的数据包），`end_sec < 0` 表示无上界；pattern 时间窗 `end_sec = -1` 不再立即过期
- `loss`/`repeate`/`null` 的 `pts_base` 视为百分比 `[0, 100]`，改为 `<` 概率判断修复差 1% 问题；`null` 支持 1..99 概率
- 多 pattern 的丢包/重复/空包判定按 func 独立累计，不再互相覆盖
- PID 直接匹配支持 `pid = 0`（PAT）与 PMT PID；`pid` 校验 `[0, 8191]` 与类型
- `parse_json` 严格校验：`pts_base` 改为 `int64_t`（`mult` 另用 `double mult_factor`），缺失/类型错/未知枚举/区间非法一律报错退出
- 随机数改为每实例 `std::mt19937`；`null` 包计数改为成员变量；`localtime` 改线程安全版本，目录递归创建并检查错误
- 修复全部日志 `printf` 格式串与实参类型不匹配

### 构建、脚本与文档（P2）

- `Makefile` 增加 `-MMD -MP` 头文件依赖与 `-include $(DEPS)`，修复 `run`/`debug` 的 `CONF` 校验，新增 `make test`
- 清理死代码与无用声明，去掉 `printPattern`/析构中的 stdout 噪音
- `makejson.py` 重写：Python 直写合法 SRT、`subprocess.run` 参数列表并检查返回码、`-y -nostdin`、修正 `force_style` 滤镜、修复 `repeate` 命名、`null` 输出名加入概率避免撞名、`-i` 改为必填且须存在、`--with-loss`/`--with-delete` 替代三引号注释块、输出名校验唯一
- `CLAUDE.md` 更名为 `AGENTS.md` 并同步全部内容，新增 `README.md`，删除 `.vscode/`
- 新增 `tests/smoke_test.py` 合成 TS 冒烟测试

## 2026-04-20

### 修复 PTS/DTS 时间戳修改功能
- 修正 `rewritePts` 函数的 MPEG-2 TS PTS 编码格式
- 输入文件改为只读模式，避免缓冲区同步问题

## 2026-04-18（补录）

### 修复 PID 模式下 media 字段可选
- 指定 `pid` 时 `media` 字段可省略，默认 `all`
- 补充 PID 模式测试用例配置

## 2026-04-18

### 重构：所有裸指针替换为智能指针
- 使用 `std::unique_ptr` 替代拥有型裸指针，自动管理内存（`FuncPattern*` 仅作非拥有观察指针）
- `TaskParam::func_pattern` 改为 `std::vector<std::unique_ptr<FuncPattern>>`
- `ModTsFile` 构造函数接收 `std::unique_ptr<TaskParam>` 转移所有权
- `ModTsFile` 内部所有 pattern 列表使用 `std::unique_ptr`
- `TsPAT::parsePAT`、`TsPMT::parsePMT` 等返回 `std::unique_ptr`
- `pat_`、`pmt_pair_list_` 使用智能指针管理
- 移除所有手动 `delete` 代码，消除内存泄漏风险
- 尝试升级 Makefile 到 C++14 以支持 `std::make_unique`（随后在 `3f3f9f3` 回退为 C++11，改用 `std::unique_ptr<T>(new T())`）

### 新增 PID 直接指定模式
- `FuncPattern` 类新增 `target_pid` 字段，支持直接指定 PID 进行修改
- JSON 配置支持可选 `"pid"` 字段，指定后直接按 PID 匹配，无需 PMT 解析
- 修改 `getPtsChange`、`shouldDeleteThisPack`、`shouldFillWithNull` 函数支持 PID 匹配
- 新增 `hasPidPattern` 辅助函数检查是否有 pattern 指定该 PID
- 即使未解析 PAT/PMT，指定 PID 的 pattern 也能生效

**用法示例：**
```json
{
  "pattern": [
    {
      "start_sec": 30,
      "end_sec": 90,
      "pid": 256,
      "func": "add",
      "pts_base": 180000
    }
  ]
}
```

### 修复日志目录不存在时程序崩溃问题
- `createLogFile` 先创建父目录 `m_logPath`，再创建月份子目录
- `initLogLevel` 时主动创建日志文件，避免首次写入时警告

## 2026-04-17

### 更新.gitignore过滤日志和临时文件
- 添加 `test.json`、`input.srt`、`*.srt` 等临时测试文件过滤
- 删除已提交的日志文件 `log/202404/202404.log`

### 增强TS解析健壮性和改进帮助文档

**TS解析修复：**
- PAT/PMT 解析添加缓冲区边界检查，防止越界访问
- `threadRunning` 添加同步字节验证 (0x47) 和读取完整性检查
- 修复 `cur_position` 越界问题（adaptation_field 长度检查）
- 空包 PID 改为标准 `0x1FFF`
- 重复包更新连续计数器，避免解码器报错

**帮助文档改进：**
- `makejson.py` 无参数时显示帮助，`-i` 参数必需
- `mod_tsfile` 帮助输出改进，清晰展示用法和操作说明

### 优化代码结构和修复潜在问题

**命名修正：**
- `TS_PACHET_LENGTH` → `TS_PACKET_LENGTH`
- `ModeTsFileStatus` → `ModTsFileStatus`
- `changeOutoutFile` → `changeOutputFile`

**内存管理优化：**
- `TsPacketHeader` 和 `OptionalPesHeader` 改用栈上对象避免频繁 new/delete
- 初始化 `cut_param_` 为 nullptr 防止未初始化崩溃

**代码质量：**
- 合并重复代码：添加 `getStreamTypeByPid()` 辅助函数
- 增强错误处理：文件打开和 JSON 解析失败后正确退出
- 消除未使用变量和编译警告

### 修复代码缺陷并添加Makefile

**代码缺陷修复：**
- `parse_json.cpp` 错误消息 `"Missing 'func'"` → `"Missing 'pts_base'"`
- `parse_json.cpp` `pat_delete/pmt_delete` 返回正确字符串而非 "null"
- `mod_ts_file.cpp` 赋值/比较混淆 `statu_ == Stop` → `statu_ = Stop`
- `mod_ts_file.cpp` `changeDTS` 减法处理与 `changePTS` 保持一致
- `mod_ts_file.cpp` 清理调试输出，核心逻辑统一使用 Log 系统（日志系统自身失败提示与 CLI 错误仍输出 stderr）
- `main.cpp` JSON 访问顺序错误，先检查 `HasMember` 再访问
- `main.cpp` `releaseTasks` 开头的 return 阻断代码执行
- `Log.cpp` `createLogFile` 添加返回值

**新增 Makefile：**
- 替代 shell 脚本，支持增量编译
- `make` 编译，`make clean` 清理

---

## 使用说明

### 编译
```bash
make
```

### 生成配置文件
```bash
python3 makejson.py -c 264 -i input.ts -o config.json --skip-ffmpeg
python3 makejson.py -c 265 -i input.ts -o config.json --skip-ffmpeg
```

### 运行
```bash
./mod_tsfile config.json
```

### PTS偏移量计算
```
pts_base = 秒数 × 90000 (90kHz时钟)

常用值：
- 0.5秒 = 45000
- 1秒   = 90000
- 2秒   = 180000
- 5秒   = 450000
```