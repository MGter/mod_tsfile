#include "mod_ts_file.h"
#include "parse_json.h"
#include <iostream>
#include <fstream>
#include <string>
#include <vector>
#include <memory>
#include <chrono>
#include <thread>
#include <rapidjson/error/en.h>
#include <common/Log.h>
#include <common/Tool.h>

void printHelp();

int main(int argc, char* argv[]) {
    bool verbose = false;
    std::string conf_path;

    // 先处理命令行参数，再初始化日志（避免 --help 也在当前目录创建 ./log）
    for (int i = 1; i < argc; i++) {
        std::string arg = argv[i];
        if (arg == "-h" || arg == "--help") {
            printHelp();
            return 0;
        } else if (arg == "-v" || arg == "--verbose") {
            verbose = true;
        } else if (!arg.empty() && arg[0] == '-') {
            std::cerr << "Unknown option: " << arg << std::endl;
            std::cerr << "Run '" << argv[0] << " --help' for usage." << std::endl;
            return 1;
        } else if (conf_path.empty()) {
            conf_path = arg;
        } else {
            std::cerr << "Too many arguments: unexpected '" << arg << "'." << std::endl;
            std::cerr << "Run '" << argv[0] << " --help' for usage." << std::endl;
            return 1;
        }
    }

    if (conf_path.empty()) {
        printHelp();
        return 0;
    }

    if (!Log::initLogLevel(verbose ? DEBUG : INFO)) {
        // 日志文件不可创建时仍继续运行，错误信息会输出到 stderr
        std::cerr << "Failed to initialize log file; log messages will be dropped (errors go to stderr)." << std::endl;
    }

    Log::info(__FILE__, __LINE__, "Starting with config: %s", conf_path.c_str());

    std::ifstream file(conf_path.c_str(), std::ios_base::in | std::ios_base::binary);
    if (!file.is_open()) {
        Log::error(__FILE__, __LINE__, "Failed to open config file: %s", conf_path.c_str());
        return 1;
    }

    std::string jsonStr((std::istreambuf_iterator<char>(file)), std::istreambuf_iterator<char>());
    file.close();

    rapidjson::Document document;
    document.Parse(jsonStr.c_str());

    if (document.HasParseError()) {
        Log::error(__FILE__, __LINE__, "JSON parse error: %s (at offset %zu)",
                   rapidjson::GetParseError_En(document.GetParseError()), document.GetErrorOffset());
        return 1;
    }

    if (!document.IsObject()) {
        Log::error(__FILE__, __LINE__, "Invalid config: root must be a JSON object.");
        return 1;
    }

    if (!document.HasMember("task_array") || !document["task_array"].IsArray()) {
        Log::error(__FILE__, __LINE__, "task_array is missing or not an array.");
        return 1;
    }

    if (document["task_array"].Empty()) {
        Log::error(__FILE__, __LINE__, "task_array is empty.");
        return 1;
    }

    rapidjson::Value& task_array = document["task_array"];

    // 解析 task 列表：任一 task 解析失败即中止
    std::vector<std::unique_ptr<TaskParam>> tasks;
    for (rapidjson::SizeType i = 0; i < task_array.Size(); i++) {
        std::unique_ptr<TaskParam> task_param(new TaskParam());
        if (!task_param->parseJson(task_array[i])) {
            Log::error(__FILE__, __LINE__, "Failed to parse task_array[%zu]; aborting.", i);
            return 1;
        }
        tasks.push_back(std::move(task_param));
    }
    Log::info(__FILE__, __LINE__, "Parsed %zu task(s).", tasks.size());

    // 启动任务线程
    std::vector<std::unique_ptr<ModTsFile>> moders;
    for (auto& task_param : tasks) {
        std::unique_ptr<ModTsFile> moder(new ModTsFile(std::move(task_param)));
        if (!moder->Start()) {
            Log::error(__FILE__, __LINE__, "Failed to start task thread; aborting.");
            for (auto& m : moders) {
                m->Stop();
            }
            return 1;
        }
        moders.push_back(std::move(moder));
    }

    // 等待所有任务结束（避免忙等）；任一任务失败则中止其余任务并返回 1
    bool failed = false;
    while (true) {
        bool all_finished = true;
        for (auto& moder : moders) {
            if (!moder->Finished()) {
                all_finished = false;
            } else if (!moder->Success()) {
                failed = true;
            }
        }
        if (failed) {
            break;
        }
        if (all_finished) {
            break;
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
    }

    if (failed) {
        for (auto& moder : moders) {
            if (!moder->Finished()) {
                moder->Stop();
            }
        }
        Log::error(__FILE__, __LINE__, "One or more tasks failed.");
        return 1;
    }

    Log::info(__FILE__, __LINE__, "Success to finish all the tasks");
    return 0;
}

void printHelp() {
    std::cout << std::endl;
    std::cout << "========================================" << std::endl;
    std::cout << "    TS File Modification Tool" << std::endl;
    std::cout << "========================================" << std::endl;
    std::cout << std::endl;

    std::cout << "USAGE:" << std::endl;
    std::cout << "    ./mod_tsfile [options] <config.json>" << std::endl;
    std::cout << std::endl;

    std::cout << "OPTIONS:" << std::endl;
    std::cout << "    -v, --verbose   Enable DEBUG level logging (default: INFO)" << std::endl;
    std::cout << "    -h, --help      Show this help and exit" << std::endl;
    std::cout << std::endl;

    std::cout << "BUILD:" << std::endl;
    std::cout << "    make           # Compile" << std::endl;
    std::cout << "    make clean     # Clean" << std::endl;
    std::cout << std::endl;

    std::cout << "OPERATIONS (pattern.func):" << std::endl;
    std::cout << "    add/minus    - Add/subtract PTS offset (pts_base ticks)" << std::endl;
    std::cout << "    sin/pulse    - Sinusoidal/alternating PTS offset (sin uses seconds as radians)" << std::endl;
    std::cout << "    mult         - Multiply PTS by factor pts_base (e.g. 0.8 / 1.2)" << std::endl;
    std::cout << "    cut          - Keep only [start_sec, end_sec)" << std::endl;
    std::cout << "    loss         - Random packet loss (pts_base = percent 0..100)" << std::endl;
    std::cout << "    repeate      - Random packet duplication (pts_base = percent 0..100)" << std::endl;
    std::cout << "    null         - Replace packets with null packets (pts_base = 0/100 always, 1..99 percent)" << std::endl;
    std::cout << "    pat_delete   - Delete PAT packets in time window" << std::endl;
    std::cout << "    pmt_delete   - Delete PMT packets in time window" << std::endl;
    std::cout << std::endl;

    std::cout << "MATCHING MODES:" << std::endl;
    std::cout << "    media: all/audio/video/others - Match by stream type" << std::endl;
    std::cout << "    pid:   <0..8191>              - Match by PID directly" << std::endl;
    std::cout << "    (pid mode bypasses PMT, works without PAT/PMT)" << std::endl;
    std::cout << std::endl;

    std::cout << "NOTES:" << std::endl;
    std::cout << "    pts_base = seconds * 90000 (90kHz); 2s offset = 180000" << std::endl;
    std::cout << "    start_sec <= t <= end_sec matches a pattern; -1 means unbounded" << std::endl;
    std::cout << "    exit code: 0 on success, 1 on any failure" << std::endl;
    std::cout << std::endl;
}
