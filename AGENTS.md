# AGENTS.md

Guidance for coding agents working in this repository.

## Project Overview

`mod_tsfile` is an MPEG-2 Transport Stream (TS) file modification tool for testing video player robustness. It modifies PTS/DTS timestamps and simulates stream errors (packet loss, duplication, null packets, PAT/PMT deletion, time-window cut) in H.264/H.265 TS streams.

Stack: C++11 (POSIX/MinGW/MSVC compatible sources), RapidJSON vendored under `include/rapidjson/`, a Python 3 config generator `makejson.py`, and a Python smoke test `tests/smoke_test.py`.

## Build and Run

```bash
# Compile (g++, C++11, -Wall -Wextra -Wformat, auto header dependencies)
make

# Run with a JSON config
./mod_tsfile config.json
./mod_tsfile -v config.json        # DEBUG logging
./mod_tsfile --help                # usage; does NOT create ./log

# Via Makefile
make run CONF=config.json
make debug CONF=config.json        # gdb
make test                          # builds synthetic TS and runs tests/smoke_test.py
make clean
```

- Exit code: `0` on success, `1` on any failure (bad CLI args, bad JSON config, task failure, I/O error).
- Logs are written to `./log/<YYYYMM>/...` in the current working directory; errors are also printed to stderr.
- On Windows without g++, any compiler supporting C++11 works (e.g. `cl /std:c++14 /EHsc /W4 /I./include src\*.cpp src\common\*.cpp`).

## Generating Test Configurations

```bash
# H.264 default (31 tasks: add/minus/sin/pulse 24 + mult 4 + null 3)
python makejson.py -c 264 -i input.ts -o output_264.json --skip-ffmpeg

# H.265 default (29 tasks)
python makejson.py -c 265 -i input.ts --skip-ffmpeg

# Include extra operation families (disabled by default)
python makejson.py -c 264 -i input.ts --with-loss --with-delete --skip-ffmpeg
```

- `-i/--input` is required and must exist.
- Without `--skip-ffmpeg`, each task produces `<output>_subtitle.ts` via ffmpeg (burned-in subtitle = task output filename) and the JSON `input_file` points to it. With `--skip-ffmpeg`, ffmpeg is skipped and `input_file` stays the `-i` file.
- `makejson.py` guarantees `output_file` values are unique and `id` is consecutive from 0.

## Architecture

- `src/main.cpp` — CLI parsing, config loading/validation, spawns one `ModTsFile` thread per task, waits with 10 ms polling and aborts remaining tasks on failure.
- `src/mod_ts_file.cpp/.h` — core TS processing: 188-byte packet parsing, PSI section reassembly, PAT/PMT parsing (CRC checked, cross-packet sections supported), PES PTS/DTS rewrite, packet drop/duplicate/null replacement, PAT/PMT deletion, `cut`.
- `src/parse_json.cpp/.h` — strict JSON config validation; defines `TaskParam`, `FuncPattern`, `PtsFunc`, `Media`.
- `src/common/Log.cpp/.h` — thread-safe logger, level filtering, `initLogLevel()` returns `bool`.
- `src/common/Tool.cpp/.h` — directory creation, time helpers, formatting helpers.

### Threading and Lifecycle

- Each task runs in its own `std::thread`. All cross-thread flags (`stop_requested_`, `be_started_`, `be_success_`) are `std::atomic`.
- `Stop()` sets `stop_requested_` and joins; the worker checks it every packet and exits promptly.
- Each `ModTsFile` owns its own `std::mt19937` (seeded per instance) so concurrent tasks do not share RNG state.
- Per-PID CC offsets are tracked so `repeate` keeps continuity counters valid for subsequent original packets.

### Supported Operations (`func`)

| Function | `pts_base` meaning | Description |
|---|---|---|
| `add` / `minus` | ticks (±2^33) | Add / subtract constant PTS/DTS offset (mod 2^33) |
| `sin` / `pulse` | ticks | Sinusoidal (seconds as radians) / alternating PTS offset |
| `mult` | factor `(0, 100]`, may be float | Multiply PTS/DTS by factor inside the time window |
| `cut` | ignored (must be number) | Keep only `[start_sec, end_sec)`; `start_sec` drops earlier packets |
| `loss` | percent `[0, 100]` | Drop matching packets with that probability |
| `repeate` | percent `[0, 100]` | Duplicate matching packets with that probability (CC offset kept) |
| `null` | percent `[0, 100]` | Replace matching packets in place with null packets (PID `0x1FFF`); 0/100 = never/always |
| `pat_delete` | ignored | Delete PAT (PID 0) packets in the time window |
| `pmt_delete` | ignored | Delete PMT packets in the time window |

Time window semantics: `start_sec = -1` means from the beginning, `end_sec = -1` means no upper bound; a pattern matches while `start_sec <= t <= end_sec` (inclusive). A pattern with `end_sec >= 0` is removed once `t > end_sec`.

### Matching Modes

- `media`: `all` / `audio` / `video` / `others` — matches by PMT stream type. Required unless `pid` is given.
- `pid`: integer `0..8191` — matches by PID directly. Bypasses PMT lookup, works without PAT/PMT (also works for PMT PID and `pid: 0`). When `pid` is present, `media` is optional and ignored for matching.
- PAT packets only match `media: all` (or `pid: 0`); PMT packets match `media: all` or the PMT's own PID.

## JSON Configuration Format

```json
{
  "task_array": [
    {
      "id": 0,
      "input_file": "input.ts",
      "output_file": "output.ts",
      "pattern": [
        {
          "start_sec": 30,
          "end_sec": 90,
          "media": "video",
          "func": "add",
          "pts_base": 180000
        },
        {
          "start_sec": -1,
          "end_sec": 180,
          "media": "all",
          "func": "cut",
          "pts_base": 0
        }
      ]
    }
  ]
}
```

Validation is strict: root must be an object, `task_array` a non-empty array; `start_sec`/`end_sec` integers `>= -1` with `start_sec <= end_sec` when both are `>= 0`; unknown `func`/`media`, missing or wrongly-typed `pts_base`, invalid `pid`, or out-of-range values abort with exit code 1.

## Stream Type Definitions

Defined in `mod_ts_file.h`: H.264/AVC (0x1b), H.265/HEVC (0x24), AAC (0x0f), MPEG-4 Audio (0x11), AVS/AVS2/AVS3 video, etc.

## Conventions

- C++11 only (no `std::make_unique`, no C++14/17 features); avoid POSIX-only types (`u_char`, `u_int64_t`) — use `uint8_t`/`uint64_t`/`int64_t`.
- Use `Log::info/warning/error/debug` with matching format specifiers (`PRIu64`/`PRId64`/`%zu`/`%.3f`); never mix `%d` with 64-bit or floating arguments.
- Owned objects use `std::unique_ptr`; raw `FuncPattern*` are non-owning observers only.
- Python scripts: standard library only, UTF-8 source, `subprocess.run(argv, check=True)` instead of `os.system`.
- Tests: `python tests/smoke_test.py <path-to-binary>` runs synthetic TS fixtures in temporary directories and does not touch the repository.
