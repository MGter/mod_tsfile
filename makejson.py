# -*- coding: utf-8 -*-
"""生成 mod_tsfile 测试用的 JSON 配置文件，并可选地为每个任务生成带字幕的输入 TS。

流程：
1. 按参数表生成任务列表（TaskParam），校验 id 连续、output_file 唯一；
2. 未指定 --skip-ffmpeg 时，为每个任务用 ffmpeg 把 -i 指定的源文件重新编码为
   <output_file>_subtitle.ts（画面下方烧录该任务 output_file 名字作为字幕），
   全部成功后才把任务的 input_file 改写为该字幕文件；任一任务失败立即报错退出，
   不写 JSON；
3. 把任务写入 JSON（先写同目录临时文件再 os.replace，避免留下半成品）。

取舍说明（P1-19 提到的“先编码一次无字幕基底再 remux/去重”优化）：
    字幕文本随任务不同（就是 output_file 名字），烧录字幕必须走视频滤镜重编码，
    无法用 -c copy 的 remux 完成；若只编码一次无字幕基底，后续每个任务仍需对基底
    再重编码一次，并不能省掉重编码次数。因此这里保持“每任务独立调用一次 ffmpeg”，
    以换取与原有行为一致的输出（同样的编码参数、同样的时长控制）和更低的实现风险；
    每个任务使用独立的临时目录与独立的输出路径，同一次运行内不存在共享的中间/输出文件。
"""
import argparse
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple, Union

Number = Union[int, float]

# 任务通用参数
DEFAULT_TASK_START_SEC = -1
DEFAULT_TASK_END_SEC = 180
DEFAULT_PATTERN_START_SEC = 30
DEFAULT_PATTERN_END_SEC = 90

# 去掉输入文件名后缀时识别的扩展名（大小写不敏感）
STRIP_SUFFIXES = (".ts", ".m2ts", ".mts", ".trp")

# 字幕相关常量
SUBTITLE_SPLIT_LENGTH = 40
SUBTITLE_TIME_RANGE = "00:00:00,000 --> 00:03:00,000"
SUBTITLE_SRT_NAME = "input.srt"
# 字幕滤镜串：任务以 cwd=任务临时目录运行，input.srt 为临时目录内的相对路径，
# 避免 Windows 下盘符/反斜杠/冒号在滤镜参数里的转义问题。
SUBTITLE_FILTER = "subtitles=input.srt:force_style='Alignment=2,MarginV=240'"


@dataclass
class TaskParam:
    """单个测试任务的参数。"""
    id: int = 0
    input_file: str = ""
    output_file: str = ""
    start_sec: int = DEFAULT_TASK_START_SEC
    end_sec: int = DEFAULT_TASK_END_SEC
    # pattern 参数
    pattern_start_sec: int = DEFAULT_PATTERN_START_SEC
    pattern_end_sec: int = DEFAULT_PATTERN_END_SEC
    pattern_media: str = "all"
    pattern_func: str = "add"
    pattern_pts_base: Number = 0


@dataclass(frozen=True)
class TaskGroup:
    """一组任务的组合表：按 media -> func -> pts_base 展开。"""
    funcs: Tuple[str, ...]
    medias: Tuple[str, ...]
    pts_bases: Tuple[Number, ...]


def remove_suffix(text: str, suffixes: Sequence[str] = STRIP_SUFFIXES) -> str:
    """大小写不敏感地去掉一个已知的容器扩展名（.ts/.TS/.m2ts 等）。"""
    lower = text.lower()
    for suffix in suffixes:
        if lower.endswith(suffix):
            return text[: -len(suffix)]
    return text


def format_number(value: Number) -> str:
    """把数值格式化为文件名片段：整数原样，小数用 %g（0.6/1.2/1.4 不补零）。"""
    if isinstance(value, int):
        return str(value)
    return format(value, "g")


def name_parse(task_param: TaskParam) -> str:
    """根据任务参数生成输出文件名。"""
    input_file = task_param.input_file
    func = task_param.pattern_func
    media = task_param.pattern_media
    start_sec = task_param.pattern_start_sec
    end_sec = task_param.pattern_end_sec
    value = task_param.pattern_pts_base
    pure_name = remove_suffix(input_file)

    if func in ("pmt_delete", "pat_delete"):
        # C++ 侧 PAT/PMT 分支只支持 media=all，这里命名统一带 media，避免以后扩展时撞名
        return f"{pure_name}_{media}_from_sec{start_sec}_to_sec{end_sec}_{func}.ts"
    if func == "null":
        # pts_base 为替换概率百分比，必须写进文件名，否则 5/10/20 三个任务会撞名
        return f"{pure_name}_{media}_from_sec{start_sec}_to_sec{end_sec}_null_{format_number(value)}_percent.ts"
    if func == "mult":
        return (f"{pure_name}_{media}_from_sec_{start_sec}_to_sec_{end_sec}_"
                f"mult_{format_number(value)}_times.ts")
    if func in ("loss", "repeate"):
        return (f"{pure_name}_{media}_from_sec_{start_sec}_to_sec_{end_sec}_"
                f"{func}_{format_number(value)}_percent.ts")
    pts_sec = value / 90000
    return (f"{pure_name}_{media}_media_from_sec_{start_sec}_to_sec_{end_sec}_"
            f"{func}_{pts_sec}_sec_pts.ts")


def build_task_groups(codec: str,
                      loss_funcs: Optional[Sequence[str]] = None,
                      delete_funcs: Optional[Sequence[str]] = None) -> List[TaskGroup]:
    """构造任务组合表。loss_funcs/delete_funcs 为 None 表示不生成对应任务。"""
    null_pts: Tuple[Number, ...] = (5, 10, 20) if codec == "264" else (5,)
    groups: List[TaskGroup] = [
        # pts change: 3 media × 4 func × 2 pts_base = 24
        TaskGroup(("add", "minus", "sin", "pulse"), ("all", "audio", "video"), (180000, 540000)),
        # time_rate_change: 1 media × 4 = 4
        TaskGroup(("mult",), ("all",), (0.6, 0.8, 1.2, 1.4)),
        # null（按百分比概率替换空包）: H.264 3 个 / H.265 1 个
        TaskGroup(("null",), ("all",), null_pts),
    ]
    if loss_funcs is not None:
        # 丢包 / 重复包，百分比 20/50，3 种 media
        groups.append(TaskGroup(tuple(loss_funcs), ("all", "audio", "video"), (20, 50)))
    if delete_funcs is not None:
        # C++ 侧 PAT/PMT 分支固定按 media=all 处理，只生成 all 变体，避免空操作任务
        for func in delete_funcs:
            groups.append(TaskGroup((func,), ("all",), (0,)))
    return groups


def build_tasks(input_file: str, groups: Sequence[TaskGroup]) -> List[TaskParam]:
    """按组合表展开任务列表，并分配连续 id。"""
    tasks: List[TaskParam] = []
    for group in groups:
        for media in group.medias:
            for func in group.funcs:
                for pts_base in group.pts_bases:
                    task = TaskParam(
                        input_file=input_file,
                        start_sec=DEFAULT_TASK_START_SEC,
                        end_sec=DEFAULT_TASK_END_SEC,
                        pattern_start_sec=DEFAULT_PATTERN_START_SEC,
                        pattern_end_sec=DEFAULT_PATTERN_END_SEC,
                        pattern_media=media,
                        pattern_func=func,
                        pattern_pts_base=pts_base,
                    )
                    task.output_file = name_parse(task)
                    tasks.append(task)
    for idx, task in enumerate(tasks):
        task.id = idx
    return tasks


def validate_tasks(tasks: Sequence[TaskParam]) -> None:
    """校验 id 连续从 0 开始、output_file 全部唯一，否则抛 ValueError。"""
    if not tasks:
        raise ValueError("没有生成任何任务")
    ids = [task.id for task in tasks]
    if ids != list(range(len(tasks))):
        raise ValueError(f"任务 id 不连续: {ids}")
    seen = set()
    duplicates = []
    for task in tasks:
        if task.output_file in seen:
            duplicates.append(task.output_file)
        seen.add(task.output_file)
    if duplicates:
        raise ValueError("output_file 存在重复: " + ", ".join(sorted(set(duplicates))))


def write_srt(path: str, text: str, split_length: int = SUBTITLE_SPLIT_LENGTH) -> None:
    """直接写合法 SRT：CRLF 换行，序号 1、时间轴、按 split_length 折行的字幕文本。"""
    lines = ["1", SUBTITLE_TIME_RANGE]
    lines.extend(text[i:i + split_length] for i in range(0, len(text), split_length))
    with open(path, "w", encoding="utf-8", newline="\r\n") as file:
        file.write("\n".join(lines) + "\n")


def build_ffmpeg_command(input_path: str, output_path: str,
                         video_encoder: str, streamid_0: str, streamid_1: str) -> List[str]:
    """以 argv 列表形式构造 ffmpeg 命令（不经过 shell，路径无需手工加引号）。"""
    return [
        "ffmpeg", "-y", "-nostdin",
        "-i", input_path,
        "-g", "25", "-r", "25", "-s", "1920x1080",
        "-c:v", video_encoder,
        "-b:v", "4000k", "-minrate", "4000k", "-maxrate", "4000k",
        "-c:a", "aac", "-b:a", "500k",
        "-bufsize", "5000k", "-nal-hrd", "cbr", "-muxrate", "5000k",
        "-vf", SUBTITLE_FILTER,
        "-streamid", f"0:{streamid_0}", "-streamid", f"1:{streamid_1}",
        output_path,
    ]


def generate_subtitled_inputs(tasks: Sequence[TaskParam], source_file: str,
                              video_encoder: str, streamid_0: str, streamid_1: str) -> None:
    """逐任务生成 <output_file>_subtitle.ts，并把 task.input_file 改写为该文件。

    只有对应 ffmpeg 调用成功后才改写 input_file；任一任务失败抛 RuntimeError。
    SRT 建在系统临时目录下（每任务一个子目录），结束后自动清理。
    """
    abs_source = os.path.abspath(source_file)
    with tempfile.TemporaryDirectory(prefix="makejson_srt_") as tmp_root:
        for task in tasks:
            task_dir = os.path.join(tmp_root, f"task_{task.id:03d}")
            os.makedirs(task_dir, exist_ok=True)
            write_srt(os.path.join(task_dir, SUBTITLE_SRT_NAME), task.output_file)

            subtitle_rel = task.output_file + "_subtitle.ts"
            subtitle_abs = os.path.abspath(subtitle_rel)
            cmd = build_ffmpeg_command(abs_source, subtitle_abs,
                                       video_encoder, streamid_0, streamid_1)
            try:
                subprocess.run(cmd, check=True, cwd=task_dir)
            except subprocess.CalledProcessError as exc:
                raise RuntimeError(
                    f"ffmpeg 执行失败 (task id={task.id}, output={task.output_file})，"
                    f"退出码 {exc.returncode}，未写入 JSON") from exc
            except OSError as exc:
                raise RuntimeError(
                    f"无法执行 ffmpeg (task id={task.id}, output={task.output_file}): "
                    f"{exc}，未写入 JSON") from exc
            # ffmpeg 成功后才改写 input_file
            task.input_file = subtitle_rel


class JsonMaker:
    def __init__(self) -> None:
        self.task_array: List[dict] = []

    def json_add(self, task_param: TaskParam) -> None:
        task = {
            "id": task_param.id,
            "input_file": task_param.input_file,
            "output_file": task_param.output_file,
            "pattern": [],
        }

        # pattern 1：被测功能
        pattern1 = {}
        pattern1["start_sec"] = task_param.pattern_start_sec
        pattern1["end_sec"] = task_param.pattern_end_sec
        pattern1["media"] = task_param.pattern_media
        pattern1["func"] = task_param.pattern_func
        pattern1["pts_base"] = task_param.pattern_pts_base
        task["pattern"].append(pattern1)

        # pattern 2：固定的 cut
        pattern2 = {}
        pattern2["start_sec"] = task_param.start_sec
        pattern2["end_sec"] = task_param.end_sec
        pattern2["media"] = "all"
        pattern2["func"] = "cut"
        pattern2["pts_base"] = 0
        task["pattern"].append(pattern2)

        self.task_array.append(task)

    def json_make(self, output_json_file: str) -> None:
        """先写同目录临时文件再原子替换，失败时不留半成品、不覆盖已有 JSON。"""
        ans = {"task_array": self.task_array}
        target = os.path.abspath(output_json_file)
        target_dir = os.path.dirname(target) or "."
        fd, tmp_path = tempfile.mkstemp(prefix=".makejson_", suffix=".tmp", dir=target_dir)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as file:
                json.dump(ans, file, indent=4)
                file.write("\n")
            os.replace(tmp_path, target)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise
        print("Success to make the output conf at " + output_json_file)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description='生成 TS 文件测试 JSON 配置文件',
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog='''
示例:
  python3 makejson.py -c 264 -i input.ts -o test.json
  python3 makejson.py -c 265 -i video.ts --skip-ffmpeg
  python3 makejson.py -c 264 -i input.ts --skip-ffmpeg --with-loss --with-delete -o all.json
  python3 makejson.py -h

默认任务(-c 264: 31 个, -c 265: 29 个):
  add/minus/sin/pulse : 3 media × 4 func × 2 pts_base (180000/540000)
  mult                : 1 media × 4 (0.6/0.8/1.2/1.4)
  null                : H.264 为 5/10/20 三个百分比, H.265 为 5 一个

--skip-ffmpeg 语义:
  默认会用 ffmpeg 把 -i 指定的源文件重新编码为 <output_file>_subtitle.ts（烧录该任务
  output_file 名字作为字幕），JSON 中 input_file 指向该字幕文件；
  指定 --skip-ffmpeg 时跳过 ffmpeg，不生成 <output_file>_subtitle.ts，
  JSON 中 input_file 直接等于 -i 传入的原文件。
''')
    parser.add_argument('-c', '--codec', type=str, choices=['264', '265'], default='264',
                        help='编码格式: 264 (H.264) 或 265 (H.265)')
    parser.add_argument('-i', '--input', type=str, required=True,
                        help='输入 TS/视频文件名 (必填，必须是已存在的文件)')
    parser.add_argument('-o', '--output', type=str, default=None,
                        help='输出 JSON 文件名 (默认 output_<codec>.json)')
    parser.add_argument('--skip-ffmpeg', action='store_true',
                        help='跳过 ffmpeg 执行，JSON 中 input_file 直接使用 -i 的原文件')
    parser.add_argument('--with-loss', nargs='*', choices=['loss', 'repeate'], default=None,
                        metavar='FUNC',
                        help='额外生成丢包/重复包任务(all/audio/video × 20/50%%); '
                             '不跟取值时同时生成 loss 和 repeate，也可只写 loss 或 repeate')
    parser.add_argument('--with-delete', nargs='*', choices=['pmt_delete', 'pat_delete'],
                        default=None, metavar='FUNC',
                        help='额外生成删除 PAT/PMT 任务(仅 media=all); '
                             '不跟取值时同时生成 pmt_delete 和 pat_delete，也可只写其中一个')
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.input.strip():
        parser.error("-i/--input 不能为空")
    if not os.path.isfile(args.input):
        parser.error(f"-i/--input 指定的文件不存在或不是普通文件: {args.input}")

    if args.codec == '264':
        video_encoder = "libx264"
        streamid_0 = "0x102"
        streamid_1 = "0x103"
    else:  # 265
        video_encoder = "libx265"
        streamid_0 = "0x100"
        streamid_1 = "0x101"

    input_file = args.input
    output_json_name = args.output if args.output else f"output_{args.codec}.json"

    loss_funcs = None
    if args.with_loss is not None:
        loss_funcs = args.with_loss if args.with_loss else ["loss", "repeate"]
    delete_funcs = None
    if args.with_delete is not None:
        delete_funcs = args.with_delete if args.with_delete else ["pmt_delete", "pat_delete"]

    print(f"编码格式: H.{args.codec}")
    print(f"输入文件: {input_file}")
    print(f"输出文件: {output_json_name}")
    print(f"视频编码器: {video_encoder}")
    print("-" * 50)

    groups = build_task_groups(args.codec, loss_funcs=loss_funcs, delete_funcs=delete_funcs)
    param_list = build_tasks(input_file, groups)

    try:
        validate_tasks(param_list)
    except ValueError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return 1

    # 未跳过 ffmpeg 时：逐任务生成带字幕的输入文件，全部成功后才写 JSON
    if not args.skip_ffmpeg:
        try:
            generate_subtitled_inputs(param_list, input_file, video_encoder, streamid_0, streamid_1)
        except RuntimeError as exc:
            print(f"错误: {exc}", file=sys.stderr)
            return 1

    # 写 JSON（原子替换）
    maker = JsonMaker()
    for param in param_list:
        maker.json_add(param)
    try:
        maker.json_make(output_json_name)
    except OSError as exc:
        print(f"错误: 写入 JSON 失败 ({output_json_name}): {exc}", file=sys.stderr)
        return 1
    print(f"Success to make the output json: {output_json_name} (共 {len(param_list)} 个任务)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
