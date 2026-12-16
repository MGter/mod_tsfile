#include "mod_ts_file.h"
#include <iostream>
#include <cmath>
#include <cinttypes>
#include <cstdio>
#include <chrono>
#include <limits>
#include <system_error>
#include "common/Log.h"

namespace {

const int64_t kPtsMod = (1LL << 33);      // 33 位 PTS 周期（2^33）
const uint64_t kPtsModU = (1ULL << 33);   // 无符号形式

// CRC-32/MPEG-2：poly=0x04C11DB7，init=0xFFFFFFFF，不反射，不取反
bool verifyCrc32Mpeg(const uint8_t* data, int len) {
    uint32_t crc = 0xFFFFFFFFu;
    for (int i = 0; i < len; i++) {
        crc ^= (static_cast<uint32_t>(data[i]) << 24);
        for (int b = 0; b < 8; b++) {
            if (crc & 0x80000000u) {
                crc = (crc << 1) ^ 0x04C11DB7u;
            } else {
                crc <<= 1;
            }
        }
    }
    return crc == 0;
}

// 校验 5 字节 PTS/DTS 字段的 marker 位
// is_dts=false: 前缀 0010 或 0011（分别对应仅 PTS 与 PTS+DTS 中的 PTS）
// is_dts=true : 前缀 0001
bool validTimestampField(const uint8_t* p, bool is_dts) {
    if (is_dts) {
        return (p[0] & 0xF0) == 0x10 && (p[0] & 0x01) && (p[2] & 0x01) && (p[4] & 0x01);
    }
    return (p[0] & 0xE0) == 0x20 && (p[0] & 0x01) && (p[2] & 0x01) && (p[4] & 0x01);
}

// 对 33 位 PTS 做模 2^33 加法（change 可为负，任意 int64_t 都不会溢出）
uint64_t wrapPtsDelta(uint64_t pts, int64_t change) {
    int64_t rem = change % kPtsMod;
    int64_t base = static_cast<int64_t>(pts % kPtsModU);
    int64_t value = (base + rem) % kPtsMod;
    if (value < 0) {
        value += kPtsMod;
    }
    return static_cast<uint64_t>(value);
}

int64_t satAdd(int64_t a, int64_t b) {
    if (b > 0 && a > std::numeric_limits<int64_t>::max() - b) {
        return std::numeric_limits<int64_t>::max();
    }
    if (b < 0 && a < std::numeric_limits<int64_t>::min() - b) {
        return std::numeric_limits<int64_t>::min();
    }
    return a + b;
}

const char* mediaName(Media media) {
    switch (media) {
        case Media::all:    return "all";
        case Media::audio:  return "audio";
        case Media::video:  return "video";
        case Media::others: return "others";
        default:            return "unknown";
    }
}

bool patternInWindow(const FuncPattern* pattern, double cur_time) {
    if (pattern->start_sec >= 0 && cur_time < static_cast<double>(pattern->start_sec)) {
        return false;
    }
    if (pattern->end_sec >= 0 && cur_time > static_cast<double>(pattern->end_sec)) {
        return false;
    }
    return true;
}

bool patternExpired(const FuncPattern* pattern, double cur_time) {
    return pattern->end_sec >= 0 && cur_time > static_cast<double>(pattern->end_sec);
}

bool patternMatches(const FuncPattern* pattern, Media media_type, int pid) {
    if (pattern->target_pid >= 0) {
        return pattern->target_pid == pid;
    }
    return pattern->media == Media::all || pattern->media == media_type;
}

}  // namespace

/*------------------------------- Base Struct -------------------------------*/
std::unique_ptr<TsPAT> TsPAT::parsePAT(const uint8_t* buffer, int buffer_length) {
    if (buffer == nullptr || buffer_length < 8) {
        return nullptr;
    }

    if (buffer[0] != 0x00) {
        return nullptr;
    }
    uint8_t byte1 = buffer[1];
    uint8_t section_syntax_indicator = (byte1 >> 7) & 0x01;
    uint8_t zero = (byte1 >> 6) & 0x01;
    if (section_syntax_indicator != 1 || zero != 0) {
        return nullptr;
    }

    int section_length = ((byte1 & 0x0F) << 8) | buffer[2];
    int total_len = 3 + section_length;
    // section_length 最小 9（transport_stream_id 2 + version 1 + section_number 1 + last_section_number 1 + CRC 4）
    if (section_length < 9 || total_len > buffer_length || total_len > 4096) {
        return nullptr;
    }
    if ((buffer[5] & 0x01) == 0) {
        // current_next_indicator == 0：尚未生效，忽略
        return nullptr;
    }
    if (!verifyCrc32Mpeg(buffer, total_len)) {
        return nullptr;
    }

    std::unique_ptr<TsPAT> packet(new TsPAT());
    packet->table_id                 = buffer[0];
    packet->section_syntax_indicator = section_syntax_indicator;
    packet->zero                     = zero;
    packet->reserved_1               = (byte1 >> 4) & 0x03;
    packet->section_length           = static_cast<unsigned>(section_length);
    packet->transport_stream_id      = static_cast<unsigned>((buffer[3] << 8) | buffer[4]);
    packet->reserved_2               = buffer[5] >> 6;
    packet->version_number           = (buffer[5] >> 1) & 0x1F;
    packet->current_next_indicator   = buffer[5] & 0x01;
    packet->section_number           = buffer[6];
    packet->last_section_number      = buffer[7];

    packet->CRC_32 = (static_cast<uint32_t>(buffer[total_len - 4]) << 24) |
                     (static_cast<uint32_t>(buffer[total_len - 3]) << 16) |
                     (static_cast<uint32_t>(buffer[total_len - 2]) << 8) |
                     (static_cast<uint32_t>(buffer[total_len - 1]));

    int program_loop_len = section_length - 9;
    for (int n = 0; n + 4 <= program_loop_len; n += 4) {
        int pos = 8 + n;
        if (pos + 3 >= total_len - 4) {
            break;
        }
        unsigned program_num = static_cast<unsigned>((buffer[pos] << 8) | buffer[pos + 1]);
        if (program_num == 0x00) {
            packet->reserved_3 = buffer[pos + 2] >> 5;
            packet->network_PID = static_cast<unsigned>(((buffer[pos + 2] & 0x1F) << 8) | buffer[pos + 3]);
        } else {
            Program pat_program;
            pat_program.program_number = program_num;
            pat_program.reserved = buffer[pos + 2] >> 5;
            pat_program.network_program_map_PID = static_cast<unsigned>(((buffer[pos + 2] & 0x1F) << 8) | buffer[pos + 3]);
            packet->program.push_back(pat_program);
        }
    }
    return packet;
}

std::unique_ptr<TsPMT> TsPMT::parsePMT(const uint8_t* buffer, int buffer_length) {
    if (buffer == nullptr || buffer_length < 12) {
        return nullptr;
    }
    if (buffer[0] != 0x02) {
        return nullptr;
    }
    uint8_t byte1 = buffer[1];
    uint8_t section_syntax_indicator = (byte1 >> 7) & 0x01;
    uint8_t zero = (byte1 >> 6) & 0x01;
    if (section_syntax_indicator != 1 || zero != 0) {
        return nullptr;
    }
    int section_length = ((byte1 & 0x0F) << 8) | buffer[2];
    int total_len = section_length + 3;
    // PMT 的 section_length 最小为 13（9 字节固定头 + 4 字节 CRC）
    if (section_length < 13 || total_len > buffer_length || total_len > 4096) {
        return nullptr;
    }
    if ((buffer[5] & 0x01) == 0) {
        // current_next_indicator == 0：尚未生效，忽略
        return nullptr;
    }
    if (!verifyCrc32Mpeg(buffer, total_len)) {
        return nullptr;
    }

    int program_info_length = ((buffer[10] & 0x0F) << 8) | buffer[11];
    int stream_info_end = total_len - 4;
    if (12 + program_info_length > stream_info_end) {
        return nullptr;
    }

    std::unique_ptr<TsPMT> packet(new TsPMT());
    packet->table_id                 = buffer[0];
    packet->section_syntax_indicator = section_syntax_indicator;
    packet->zero                     = zero;
    packet->reserved_1               = (byte1 >> 4) & 0x03;
    packet->section_length           = static_cast<unsigned>(section_length);
    packet->program_number           = static_cast<unsigned>((buffer[3] << 8) | buffer[4]);
    packet->reserved_2               = buffer[5] >> 6;
    packet->version_number           = (buffer[5] >> 1) & 0x1F;
    packet->current_next_indicator   = buffer[5] & 0x01;
    packet->section_number           = buffer[6];
    packet->last_section_number      = buffer[7];
    packet->reserved_3               = buffer[8] >> 5;
    packet->PCR_PID                  = static_cast<unsigned>(((buffer[8] & 0x1F) << 8) | buffer[9]);
    packet->reserved_4               = buffer[10] >> 4;
    packet->program_info_length      = static_cast<unsigned>(program_info_length);
    packet->CRC_32 = (static_cast<uint32_t>(buffer[total_len - 4]) << 24) |
                     (static_cast<uint32_t>(buffer[total_len - 3]) << 16) |
                     (static_cast<uint32_t>(buffer[total_len - 2]) << 8) |
                     (static_cast<uint32_t>(buffer[total_len - 1]));

    int pos = 12 + program_info_length;
    while (pos + 5 <= stream_info_end) {
        TsPmtStream pmt_stream;
        pmt_stream.stream_type = buffer[pos];
        pmt_stream.elementary_PID = static_cast<unsigned>(((buffer[pos + 1] & 0x1F) << 8) | buffer[pos + 2]);
        pmt_stream.ES_info_length = static_cast<unsigned>(((buffer[pos + 3] & 0x0F) << 8) | buffer[pos + 4]);
        if (pos + 5 + static_cast<int>(pmt_stream.ES_info_length) > stream_info_end) {
            return nullptr;
        }
        pmt_stream.descriptor.assign(buffer + pos + 5,
                                     buffer + pos + 5 + static_cast<int>(pmt_stream.ES_info_length));
        pos += 5 + static_cast<int>(pmt_stream.ES_info_length);
        packet->PMT_Stream.push_back(pmt_stream);
    }
    return packet;
}

/*------------------------------- Working Func -------------------------------*/
ModTsFile::ModTsFile(std::unique_ptr<TaskParam> task_param)
    : be_started_(false), be_success_(false), finished_(false), stop_requested_(false),
      has_start_pts_(false), start_pts_(0), cur_pts_(0), cur_time_(0.0),
      start_time_(-1.0), end_time_(-1.0), rng_(0) {
    std::memset(buffer, 0, sizeof(buffer));
    task_param_ = std::move(task_param);
    arrangeParamList();
}

ModTsFile::~ModTsFile() {
    Stop();
}

bool ModTsFile::Start() {
    if (be_started_.load(std::memory_order_acquire)) {
        Log::error(__FILE__, __LINE__, "Task is already started.");
        return false;
    }
    if (task_param_ == nullptr) {
        Log::error(__FILE__, __LINE__, "Task parameter is null.");
        return false;
    }

    // 开启输入文件（只读模式）
    file_in_.open(task_param_->input_file.c_str(), std::ios_base::in | std::ios_base::binary);
    if (!file_in_.is_open()) {
        Log::error(__FILE__, __LINE__, "Failed to open the input file: %s", task_param_->input_file.c_str());
        return false;
    }

    // 开启输出文件
    file_out_.open(task_param_->output_file.c_str(), std::ios_base::out | std::ios_base::binary | std::ios_base::trunc);
    if (!file_out_.is_open()) {
        Log::error(__FILE__, __LINE__, "Failed to open the output file: %s", task_param_->output_file.c_str());
        file_in_.close();
        return false;
    }

    // 重置所有运行时状态，支持 Stop 后再次 Start
    be_success_.store(false, std::memory_order_release);
    finished_.store(false, std::memory_order_release);
    stop_requested_.store(false, std::memory_order_release);

    has_start_pts_ = false;
    start_pts_ = 0;
    cur_pts_ = 0;
    cur_time_ = 0.0;
    if (cut_param_ != nullptr) {
        start_time_ = cut_param_->start_sec;
        end_time_ = cut_param_->end_sec;
    } else {
        start_time_ = -1.0;
        end_time_ = -1.0;
    }
    pat_.reset();
    pmt_pair_list_.clear();
    psi_buffers_.clear();
    psi_parse_warned_.clear();
    cc_shift_.clear();

    get_packet_cnt = 0;
    write_packet_cnt = 0;
    repeated_pack_cnt = 0;
    lossed_pack_cnt = 0;
    cut_skipped_cnt = 0;
    pat_packet_cnt = 0;
    pmt_packet_cnt = 0;
    audio_pack_cnt = 0;
    video_pack_cnt = 0;
    unknown_packet_cnt = 0;
    null_pid_packet_cnt = 0;
    adaptation_only_cnt = 0;
    scrambled_pack_cnt = 0;
    null_pack_cnt = 0;

    // 每个任务独立的随机数种子
    std::random_device rd;
    uint64_t seed = (static_cast<uint64_t>(rd()) << 32) ^ static_cast<uint64_t>(rd());
    seed ^= static_cast<uint64_t>(std::chrono::high_resolution_clock::now().time_since_epoch().count());
    seed ^= static_cast<uint64_t>(reinterpret_cast<uintptr_t>(this));
    rng_.seed(static_cast<std::mt19937::result_type>(seed));

    try {
        parsing_thread_ = std::thread(&ModTsFile::doParsing, this);
    } catch (const std::system_error& e) {
        Log::error(__FILE__, __LINE__, "Failed to start parsing thread: %s", e.what());
        if (file_out_.is_open()) file_out_.close();
        if (file_in_.is_open()) file_in_.close();
        return false;
    }

    be_started_.store(true, std::memory_order_release);
    Log::debug(__FILE__, __LINE__, "Started task thread for %s", task_param_->output_file.c_str());
    return true;
}

void ModTsFile::Stop() {
    if (parsing_thread_.joinable()) {
        stop_requested_.store(true, std::memory_order_release);
        parsing_thread_.join();
    }

    if (file_out_.is_open()) {
        file_out_.close();
    }
    if (file_in_.is_open()) {
        file_in_.close();
    }
    be_started_.store(false, std::memory_order_release);
    Log::debug(__FILE__, __LINE__, "Stopped task thread");
}

bool ModTsFile::Finished() const {
    return finished_.load(std::memory_order_acquire);
}

bool ModTsFile::Success() const {
    return be_success_.load(std::memory_order_acquire);
}

bool ModTsFile::arrangeParamList() {
    if (task_param_ == nullptr) {
        return false;
    }
    // cut_param_:          cut
    // pts_pattern_list_:   add、minus、sin、pulse、mult
    // loss_repeat_list_:   loss、repeate、pat_delete、pmt_delete
    // ts_err_list_:        null

    for (auto& func : task_param_->func_pattern) {
        if (func == nullptr) {
            continue;
        }
        switch (func->pts_func) {
        case PtsFunc::cut:
            if (cut_param_ == nullptr) {
                cut_param_ = std::move(func);
                start_time_ = cut_param_->start_sec;
                end_time_ = cut_param_->end_sec;
            } else {
                Log::warning(__FILE__, __LINE__, "Multiple cut patterns found, only the first one is used.");
            }
            break;
        case PtsFunc::add:
        case PtsFunc::minus:
        case PtsFunc::sin:
        case PtsFunc::pulse:
        case PtsFunc::mult:
            pts_pattern_list_.push_back(std::move(func));
            break;
        case PtsFunc::repeate:
        case PtsFunc::pat_delete:
        case PtsFunc::pmt_delete:
        case PtsFunc::loss:
            loss_repeat_list_.push_back(std::move(func));
            break;
        case PtsFunc::null:
            ts_err_list_.push_back(std::move(func));
            break;
        case PtsFunc::others:
        default:
            break;
        }
    }
    task_param_->func_pattern.clear();
    return true;
}

void ModTsFile::doParsing() {
    ModTsFileStatus statu = ModTsFileStatus::Running;
    while (statu != ModTsFileStatus::Stop && statu != ModTsFileStatus::Err) {
        if (stop_requested_.load(std::memory_order_acquire)) {
            statu = ModTsFileStatus::Stop;
            break;
        }
        statu = threadRunning();
    }

    threadDeinit();
    be_success_.store(statu != ModTsFileStatus::Err, std::memory_order_release);
    finished_.store(true, std::memory_order_release);
    Log::debug(__FILE__, __LINE__, "Exit the parsing thread");
}

void ModTsFile::threadDeinit() {
    Log::info(__FILE__, __LINE__, "get ts cnt: %" PRId64, static_cast<int64_t>(get_packet_cnt));
    Log::info(__FILE__, __LINE__, "write ts cnt: %" PRId64, static_cast<int64_t>(write_packet_cnt));
    Log::info(__FILE__, __LINE__, "repeated pack cnt: %" PRId64 ", lossed pack cnt: %" PRId64 ", cut skipped pack cnt: %" PRId64,
              static_cast<int64_t>(repeated_pack_cnt), static_cast<int64_t>(lossed_pack_cnt),
              static_cast<int64_t>(cut_skipped_cnt));
    Log::info(__FILE__, __LINE__, "pat packet cnt: %" PRId64 ", pmt packet cnt: %" PRId64,
              static_cast<int64_t>(pat_packet_cnt), static_cast<int64_t>(pmt_packet_cnt));
    Log::info(__FILE__, __LINE__, "audio packet cnt: %" PRId64 ", video packet cnt: %" PRId64,
              static_cast<int64_t>(audio_pack_cnt), static_cast<int64_t>(video_pack_cnt));
    Log::info(__FILE__, __LINE__, "null pack written: %" PRId64, static_cast<int64_t>(null_pack_cnt));
    Log::info(__FILE__, __LINE__, "unknown packet cnt: %" PRId64 ", null pid packet cnt: %" PRId64
              ", adaptation only cnt: %" PRId64 ", scrambled cnt: %" PRId64,
              static_cast<int64_t>(unknown_packet_cnt), static_cast<int64_t>(null_pid_packet_cnt),
              static_cast<int64_t>(adaptation_only_cnt), static_cast<int64_t>(scrambled_pack_cnt));
    if (!file_out_) {
        Log::error(__FILE__, __LINE__, "Output stream is in a failed state.");
    }
}

// 从 PSI 负载中提取完成的 section（支持 pointer_field 与跨包重组）
std::vector<std::vector<uint8_t>> ModTsFile::extractPsiSections(int pid, int payload_start, bool pusi) {
    std::vector<std::vector<uint8_t>> sections;
    if (payload_start < 0 || payload_start >= TS_PACKET_LENGTH) {
        return sections;
    }

    std::vector<uint8_t>& buf = psi_buffers_[pid];

    auto tryComplete = [&]() {
        if (buf.size() < 3) {
            return;
        }
        int section_length = ((buf[1] & 0x0F) << 8) | buf[2];
        int total_len = 3 + section_length;
        if (total_len < 4 || total_len > 4093) {
            buf.clear();
            return;
        }
        if (buf.size() >= static_cast<size_t>(total_len)) {
            sections.emplace_back(buf.begin(), buf.begin() + total_len);
            // 同一个 TS 包内剩余的字节是填充或下一段（暂不处理），直接清空当前 section 缓冲
            buf.clear();
        }
    };

    auto checkBufferCap = [&]() {
        if (buf.size() > 8192) {
            Log::warning(__FILE__, __LINE__, "PSI reassembly buffer overflow on PID %d, dropped", pid);
            buf.clear();
        }
    };

    if (pusi) {
        int pointer = buffer[payload_start];
        int new_start = payload_start + 1 + pointer;
        if (new_start > TS_PACKET_LENGTH) {
            Log::warning(__FILE__, __LINE__, "Invalid PSI pointer_field %d on PID %d", pointer, pid);
            buf.clear();
            return sections;
        }
        // pointer_field 之前是上一个 section 的尾部
        if (!buf.empty() && new_start > payload_start + 1) {
            buf.insert(buf.end(), buffer + payload_start + 1, buffer + new_start);
            checkBufferCap();
            if (!buf.empty()) {
                tryComplete();
            }
        }
        if (buf.empty()) {
            buf.assign(buffer + new_start, buffer + TS_PACKET_LENGTH);
        } else {
            // 上一个 section 尚未完整（异常情况），丢弃后以新 section 为准
            buf.assign(buffer + new_start, buffer + TS_PACKET_LENGTH);
        }
        if (!buf.empty()) {
            tryComplete();
        }
    } else {
        if (buf.empty()) {
            // 没有起始的续包，忽略
            return sections;
        }
        buf.insert(buf.end(), buffer + payload_start, buffer + TS_PACKET_LENGTH);
        checkBufferCap();
        if (!buf.empty()) {
            tryComplete();
        }
    }
    return sections;
}

ModTsFileStatus ModTsFile::processPayloadPacket(Media media_type, int pid, int payload_pos,
                                                bool pusi, int& loss_repeat_ans) {
    std::pair<unsigned, unsigned> pts_pair(0, 0);
    if (pusi) {
        pts_pair = findPtsfromPes(&buffer[payload_pos], TS_PACKET_LENGTH - payload_pos);
    }

    int64_t final_pts_change = 0;
    bool have_pts = false;
    bool have_dts = false;
    int pts_pos = 0;
    int dts_pos = 0;

    if (pts_pair.first != 0) {
        int pos = payload_pos + static_cast<int>(pts_pair.first);
        if (pos + 5 <= TS_PACKET_LENGTH) {
            have_pts = true;
            pts_pos = pos;
        }
    }
    if (pts_pair.second != 0) {
        int pos = payload_pos + static_cast<int>(pts_pair.second);
        if (pos + 5 <= TS_PACKET_LENGTH) {
            have_dts = true;
            dts_pos = pos;
        }
    }

    if (have_pts) {
        uint64_t pts = combinePts(&buffer[pts_pos]);
        if (!has_start_pts_) {
            start_pts_ = pts;
            has_start_pts_ = true;
            Log::debug(__FILE__, __LINE__, "Start pts set to %" PRIu64 " for %s pid %d",
                       start_pts_, mediaName(media_type), pid);
        }
        cur_pts_ = pts;
        cur_time_ = getTimeDiff(start_pts_, cur_pts_);

        Log::debug(__FILE__, __LINE__, "Cur %s pid %d time: %.3f, pts: %" PRIu64 ", dts: %d",
                   mediaName(media_type), pid, cur_time_, cur_pts_, have_dts ? 1 : 0);

        // cut 终点：时间到达/超过 end_sec 后停止（保留 [start, end)）
        if (end_time_ >= 0 && cur_time_ >= end_time_) {
            Log::info(__FILE__, __LINE__, "Over time at %.3f (end %.3f), stop", cur_time_, end_time_);
            return ModTsFileStatus::Stop;
        }

        int64_t pts_change = getPtsChange(media_type, pid, cur_pts_);
        if (pts_change != 0) {
            uint8_t prefix_bits = have_dts ? 0x3 : 0x2;
            if (changePTS(&buffer[pts_pos], TS_PACKET_LENGTH - pts_pos, pts_change, prefix_bits)) {
                final_pts_change = pts_change;
                Log::debug(__FILE__, __LINE__, "Change pts at %.3f for %s pid %d, add %" PRId64,
                           cur_time_, mediaName(media_type), pid, pts_change);
            }
        }
    }

    if (have_dts) {
        if (final_pts_change != 0) {
            changeDTS(&buffer[dts_pos], TS_PACKET_LENGTH - dts_pos, final_pts_change);
        }
    }

    // 如果需要替换为空包
    if (shouldFillWithNull(media_type, pid)) {
        Log::debug(__FILE__, __LINE__, "Fill with a null pack for %s pid %d", mediaName(media_type), pid);
        writeNullPack(reinterpret_cast<char*>(buffer), TS_PACKET_LENGTH);
    }

    // 对时间进行更新后再决定对本包的处理
    loss_repeat_ans = shouldDeleteThisPack(media_type, pid);
    return ModTsFileStatus::Running;
}

ModTsFileStatus ModTsFile::threadRunning() {
    int loss_repeat_ans = 0;        // 判断是否增删包
    int cur_position = 0;           // 当前包处理位置

    if (!file_in_.read(reinterpret_cast<char*>(buffer), TS_PACKET_LENGTH)) {
        std::streamsize got = file_in_.gcount();
        if (got == 0) {
            Log::info(__FILE__, __LINE__, "Success to reach the end of file, get %" PRId64 " ts packets",
                      static_cast<int64_t>(get_packet_cnt));
        } else {
            Log::warning(__FILE__, __LINE__, "Trailing incomplete packet (%" PRId64 " bytes) ignored at EOF",
                          static_cast<int64_t>(got));
        }
        return ModTsFileStatus::Stop;
    }
    // 只有完整读入一个包才计数
    get_packet_cnt++;

    // 解析 TS 头
    TsPacketHeader ts_header;
    ts_header.sync_byte = buffer[0];
    ts_header.transport_error_indicator = (buffer[1] >> 7) & 0x01;
    ts_header.payload_unit_start_indicator = (buffer[1] >> 6) & 0x01;
    ts_header.transport_priority = (buffer[1] >> 5) & 0x01;
    ts_header.pid = static_cast<unsigned>(((buffer[1] & 0x1F) << 8) | buffer[2]);
    ts_header.transport_scrambling_control = (buffer[3] >> 6) & 0x03;
    ts_header.adaption_field_control = (buffer[3] >> 4) & 0x03;
    ts_header.continuity_counter = buffer[3] & 0x0F;

    // 验证同步字节（必须是 0x47）
    if (ts_header.sync_byte != 0x47) {
        Log::error(__FILE__, __LINE__, "Invalid sync byte: 0x%02X, expected 0x47", ts_header.sync_byte);
        unknown_packet_cnt++;
        if (!writePacket(buffer)) {
            return ModTsFileStatus::Err;
        }
        return ModTsFileStatus::Running;
    }

    if (ts_header.transport_error_indicator == 1) {
        Log::debug(__FILE__, __LINE__, "Transport error indicator set, packet may be corrupted");
    }

    // 加扰包不解析、不修改，原样透传
    if (ts_header.transport_scrambling_control != 0) {
        scrambled_pack_cnt++;
        if (!writePacket(buffer)) {
            return ModTsFileStatus::Err;
        }
        return ModTsFileStatus::Running;
    }

    const unsigned afc = ts_header.adaption_field_control;
    cur_position = 4;

    if (afc == 0x0) {
        // 保留值，无定义，原样透传
        unknown_packet_cnt++;
        if (!writePacket(buffer)) {
            return ModTsFileStatus::Err;
        }
        return ModTsFileStatus::Running;
    }
    if (afc == 0x2) {
        // 仅自适应区，没有负载：只校验长度并原样写出，不进入载荷处理
        int adaptation_field_length = buffer[cur_position];
        if (cur_position + 1 + adaptation_field_length > TS_PACKET_LENGTH) {
            Log::error(__FILE__, __LINE__, "Invalid adaptation field length: %d", adaptation_field_length);
            unknown_packet_cnt++;
        } else {
            adaptation_only_cnt++;
        }
        if (!writePacket(buffer)) {
            return ModTsFileStatus::Err;
        }
        return ModTsFileStatus::Running;
    }
    if (afc == 0x3) {
        int adaptation_field_length = buffer[cur_position];
        if (cur_position + 1 + adaptation_field_length > TS_PACKET_LENGTH) {
            Log::error(__FILE__, __LINE__, "Invalid adaptation field length: %d", adaptation_field_length);
            unknown_packet_cnt++;
            if (!writePacket(buffer)) {
                return ModTsFileStatus::Err;
            }
            return ModTsFileStatus::Running;
        }
        cur_position += 1 + adaptation_field_length;
        if (cur_position >= TS_PACKET_LENGTH) {
            // 无实际负载（自适应区占满剩余空间）
            adaptation_only_cnt++;
            if (!writePacket(buffer)) {
                return ModTsFileStatus::Err;
            }
            return ModTsFileStatus::Running;
        }
    }
    // afc == 0x1 或 afc == 0x3 且有负载

    const int pid = static_cast<int>(ts_header.pid);
    const bool pusi = ts_header.payload_unit_start_indicator == 0b1;

    // 空包 PID 0x1FFF 直接透传
    if (pid == NULL_PID) {
        null_pid_packet_cnt++;
        if (!writePacket(buffer)) {
            return ModTsFileStatus::Err;
        }
        return ModTsFileStatus::Running;
    }

    // PAT 表
    if (pid == 0) {
        pat_packet_cnt++;
        std::vector<std::vector<uint8_t>> sections = extractPsiSections(0, cur_position, pusi);
        for (const auto& sec : sections) {
            if (sec.size() < 8) {
                continue;
            }
            std::unique_ptr<TsPAT> new_pat = TsPAT::parsePAT(sec.data(), static_cast<int>(sec.size()));
            if (new_pat != nullptr) {
                Log::debug(__FILE__, __LINE__, "Success to read a pat with %zu programs", new_pat->program.size());
                pat_ = std::move(new_pat);
                refreshPmtPidList();
            } else if ((sec[5] & 0x01) == 0) {
                Log::debug(__FILE__, __LINE__, "Ignore PAT section with current_next_indicator=0");
            } else {
                if (psi_parse_warned_.insert(0).second) {
                    Log::warning(__FILE__, __LINE__, "Failed to parse PAT section on PID 0 (warning shown once)");
                }
            }
        }

        // 针对 PID 0 的显式 pattern（pts/null/loss 等）
        if (hasPidPattern(0) && shouldFillWithNull(Media::others, 0)) {
            writeNullPack(reinterpret_cast<char*>(buffer), TS_PACKET_LENGTH);
        }
        loss_repeat_ans = shouldDeleteThisPack(Media::all, 0);
    }
    else if (pat_ != nullptr) {
        // PMT 表
        if (isPmtPacket(pid)) {
            pmt_packet_cnt++;
            std::vector<std::vector<uint8_t>> sections = extractPsiSections(pid, cur_position, pusi);
            for (const auto& sec : sections) {
                if (sec.size() < 12) {
                    continue;
                }
                std::unique_ptr<TsPMT> cur_pmt = TsPMT::parsePMT(sec.data(), static_cast<int>(sec.size()));
                if (cur_pmt != nullptr) {
                    if (hasPmtNodeFromList(pid)) {
                        refreshPmtNodeIntoList(pid, std::move(cur_pmt));
                    } else {
                        pmt_pair_list_.push_back(std::make_pair(pid, std::move(cur_pmt)));
                    }
                } else if ((sec[5] & 0x01) == 0) {
                    Log::debug(__FILE__, __LINE__, "Ignore PMT section with current_next_indicator=0 on PID %d", pid);
                } else {
                    if (psi_parse_warned_.insert(pid).second) {
                        Log::warning(__FILE__, __LINE__, "Failed to parse PMT section on PID %d (warning shown once)", pid);
                    }
                }
            }

            // 针对 PMT PID 的显式 pattern
            if (hasPidPattern(pid) && shouldFillWithNull(Media::others, pid)) {
                writeNullPack(reinterpret_cast<char*>(buffer), TS_PACKET_LENGTH);
            }
            loss_repeat_ans = shouldDeleteThisPack(Media::all, pid);
        }
        // audio 包
        else if (isAudioPacket(pid)) {
            audio_pack_cnt++;
            ModTsFileStatus status = processPayloadPacket(Media::audio, pid, cur_position, pusi, loss_repeat_ans);
            if (status != ModTsFileStatus::Running) {
                return status;
            }
        }
        // video 包
        else if (isVideoPacket(pid)) {
            video_pack_cnt++;
            ModTsFileStatus status = processPayloadPacket(Media::video, pid, cur_position, pusi, loss_repeat_ans);
            if (status != ModTsFileStatus::Running) {
                return status;
            }
        }
        // PID 直接匹配模式
        else if (hasPidPattern(pid)) {
            ModTsFileStatus status = processPayloadPacket(Media::others, pid, cur_position, pusi, loss_repeat_ans);
            if (status != ModTsFileStatus::Running) {
                return status;
            }
        }
        else {
            unknown_packet_cnt++;
        }
    }
    // 未解析出 PAT，但如果有 PID pattern，仍然可以处理
    else if (hasPidPattern(pid)) {
        ModTsFileStatus status = processPayloadPacket(Media::others, pid, cur_position, pusi, loss_repeat_ans);
        if (status != ModTsFileStatus::Running) {
            return status;
        }
    }
    else {
        Log::debug(__FILE__, __LINE__, "No PAT available yet, packet on PID %d passed through", pid);
        unknown_packet_cnt++;
    }

    // cut 起点：丢弃 start_sec 之前的数据包（只保留 [start, end)）
    if (start_time_ > 0 && cur_time_ < start_time_) {
        cut_skipped_cnt++;
        return ModTsFileStatus::Running;
    }

    if (loss_repeat_ans > 0) {
        repeated_pack_cnt++;
        Log::debug(__FILE__, __LINE__, "Repeat a ts pack at time %.3f, pid %d", cur_time_, pid);

        // 写入原始包（写入时应用该 PID 当前的 CC 偏移）
        if (!writePacket(buffer)) {
            return ModTsFileStatus::Err;
        }

        // 创建重复包，连续计数器 +1
        uint8_t repeat_buffer[TS_PACKET_LENGTH];
        std::memcpy(repeat_buffer, buffer, TS_PACKET_LENGTH);
        uint8_t cc = static_cast<uint8_t>(repeat_buffer[3] & 0x0F);
        cc = static_cast<uint8_t>((cc + 1) & 0x0F);
        repeat_buffer[3] = static_cast<uint8_t>((repeat_buffer[3] & 0xF0) | cc);
        if (!writeOutput(repeat_buffer)) {
            return ModTsFileStatus::Err;
        }
        // 后续同 PID 原始包的 CC 需要持续 +1（模 16）
        if (pid != NULL_PID) {
            int shift = cc_shift_[pid];
            cc_shift_[pid] = (shift + 1) & 0x0F;
        }
        return ModTsFileStatus::Running;
    }
    else if (loss_repeat_ans < 0) {
        lossed_pack_cnt++;
        Log::debug(__FILE__, __LINE__, "Delete a ts pack at time %.3f, pid %d", cur_time_, pid);
        return ModTsFileStatus::Running;
    }
    else {
        if (!writePacket(buffer)) {
            return ModTsFileStatus::Err;
        }
        return ModTsFileStatus::Running;
    }
}

// 获得叠加的跳变
int64_t ModTsFile::getPtsChange(Media media_type, int pid, uint64_t cur_pts) {
    int64_t pts_change = 0;
    for (auto iter = pts_pattern_list_.begin(); iter != pts_pattern_list_.end(); ) {
        FuncPattern* pattern = iter->get();
        // 超过 end_sec 的 pattern 删除；end_sec < 0 表示无终点
        if (patternExpired(pattern, cur_time_)) {
            Log::debug(__FILE__, __LINE__, "At sec %.3f, pts pattern overtime, remove pattern", cur_time_);
            iter = pts_pattern_list_.erase(iter);
            continue;
        }
        if (patternMatches(pattern, media_type, pid) && patternInWindow(pattern, cur_time_)) {
            int64_t base_pts = pattern->pts_base;
            switch (pattern->pts_func) {
            case PtsFunc::add:
                pts_change = satAdd(pts_change, base_pts);
                break;
            case PtsFunc::minus:
                pts_change = satAdd(pts_change, -base_pts);
                break;
            case PtsFunc::sin: {
                // 注意：sin 的参数为 cur_time_ 弧度（周期 2π 秒）
                double value = std::sin(cur_time_) * static_cast<double>(base_pts);
                pts_change = satAdd(pts_change, static_cast<int64_t>(value));
                break;
            }
            case PtsFunc::pulse: {
                int64_t delta = (std::sin(cur_time_) >= 0.0) ? base_pts : -base_pts;
                pts_change = satAdd(pts_change, delta);
                break;
            }
            case PtsFunc::mult: {
                // 叠加语义：每个 pattern 独立基于原始 cur_pts 计算增量，再相加
                double new_pts = pattern->mult_factor * static_cast<double>(cur_pts);
                if (std::isfinite(new_pts) && new_pts >= 0.0 && new_pts <= 9.0e18) {
                    int64_t delta = static_cast<int64_t>(new_pts) - static_cast<int64_t>(cur_pts);
                    pts_change = satAdd(pts_change, delta);
                    Log::debug(__FILE__, __LINE__, "mult func at %.3f sec, pts_change: %" PRId64 ", cur_pts: %" PRIu64,
                               cur_time_, delta, cur_pts);
                } else {
                    Log::warning(__FILE__, __LINE__, "mult func produced out-of-range pts at %.3f sec, skipped", cur_time_);
                }
                break;
            }
            default:
                break;
            }
        }
        ++iter;
    }
    return pts_change;
}

// 修改 PTS，增加 pts_change 值（模 2^33）
bool ModTsFile::changePTS(uint8_t* buffer, int buffer_length, int64_t pts_change, uint8_t prefix_bits) {
    if (buffer == nullptr || buffer_length < 5) {
        return false;
    }
    uint64_t pts_num = combinePts(buffer);
    uint64_t new_pts = wrapPtsDelta(pts_num, pts_change);
    Log::debug(__FILE__, __LINE__, "changePTS: old %" PRIu64 ", delta %" PRId64 ", new %" PRIu64,
               pts_num, pts_change, new_pts);
    rewritePts(reinterpret_cast<char*>(buffer), new_pts, prefix_bits);
    return true;
}

// 修改 DTS，增加 dts_change 值（模 2^33）
bool ModTsFile::changeDTS(uint8_t* buffer, int buffer_length, int64_t dts_change) {
    if (buffer == nullptr || buffer_length < 5) {
        return false;
    }
    uint64_t dts_num = combinePts(buffer);
    uint64_t new_dts = wrapPtsDelta(dts_num, dts_change);
    Log::debug(__FILE__, __LINE__, "changeDTS: old %" PRIu64 ", delta %" PRId64 ", new %" PRIu64,
               dts_num, dts_change, new_dts);
    rewritePts(reinterpret_cast<char*>(buffer), new_dts, 0x1);
    return true;
}

// 覆写 pts（MPEG-2 TS PTS 格式）
// prefix_bits: 0x2 = 仅 PTS（0010）；0x3 = PTS+DTS 中的 PTS（0011）；0x1 = DTS（0001）
void ModTsFile::rewritePts(char* payload, uint64_t pts, uint8_t prefix_bits) {
    payload[0] = static_cast<char>(((prefix_bits & 0x0F) << 4) | 0x01 | (((pts >> 30) & 0x07ULL) << 1));
    payload[1] = static_cast<char>((pts >> 22) & 0xFFULL);
    payload[2] = static_cast<char>(0x01 | ((pts >> 14) & 0xFEULL));
    payload[3] = static_cast<char>((pts >> 7) & 0xFFULL);
    payload[4] = static_cast<char>(0x01 | ((pts << 1) & 0xFEULL));
}

std::pair<unsigned, unsigned> ModTsFile::findPtsfromPes(const uint8_t* buffer, int buffer_length) {
    if (buffer == nullptr || buffer_length < 9) {
        return std::make_pair(0u, 0u);
    }

    // 起始码 0x000001
    if (buffer[0] != 0x00 || buffer[1] != 0x00 || buffer[2] != 0x01) {
        return std::make_pair(0u, 0u);
    }

    uint8_t stream_id = buffer[3];
    switch (stream_id) {
    case STREAM_ID_PROGRAM_STREAM_MAP:
    case STREAM_ID_PADDING_STREAM:
    case STREAM_ID_PRIVATE_STREAM_2:
    case STREAM_ID_ECM_STREAM:
    case STREAM_ID_EMM_STREAM:
    case STREAM_ID_DSMCC_STREAM:
    case STREAM_ID_H222_E_STREAM:
    case STREAM_ID_PROGRAM_STREAM_DIRECTORY:
        return std::make_pair(0u, 0u);
    default:
        break;
    }

    int cur_position = 6;  // 3 字节起始码 + 1 字节 stream_id + 2 字节 pes_packet_length
    if (buffer_length - cur_position < 3) {
        return std::make_pair(0u, 0u);
    }

    uint8_t byte0 = buffer[cur_position];
    uint8_t byte1 = buffer[cur_position + 1];
    uint8_t marker_bits = (byte0 >> 6) & 0x03;
    uint8_t pts_dts_indicator = (byte1 >> 6) & 0x03;

    if (marker_bits != 2) {
        return std::make_pair(0u, 0u);
    }
    if (pts_dts_indicator == 0x00) {
        return std::make_pair(0u, 0u);
    }

    cur_position += 3;  // 跳过 optional PES header 的 flags + header_length

    if (pts_dts_indicator == 0b11) {
        // PTS + DTS：各 5 字节
        if (buffer_length - cur_position < 10) {
            return std::make_pair(0u, 0u);
        }
        if (!validTimestampField(buffer + cur_position, false) ||
            !validTimestampField(buffer + cur_position + 5, true)) {
            return std::make_pair(0u, 0u);
        }
        return std::make_pair(static_cast<unsigned>(cur_position), static_cast<unsigned>(cur_position + 5));
    }
    if (pts_dts_indicator == 0b10) {
        // 仅 PTS
        if (buffer_length - cur_position < 5) {
            return std::make_pair(0u, 0u);
        }
        if (!validTimestampField(buffer + cur_position, false)) {
            return std::make_pair(0u, 0u);
        }
        return std::make_pair(static_cast<unsigned>(cur_position), 0u);
    }
    // 0b01 是禁止值
    return std::make_pair(0u, 0u);
}

// 从字节中获取 pts 的数据（PTS 和 DTS 储存数值的位置相同）
uint64_t ModTsFile::combinePts(const uint8_t buffer[5]) const {
    uint64_t pts_num = 0;
    pts_num |= (static_cast<uint64_t>(buffer[0]) & 0x0EULL) << 29;
    pts_num |= (static_cast<uint64_t>(buffer[1]) & 0xFFULL) << 22;
    pts_num |= (static_cast<uint64_t>(buffer[2]) & 0xFEULL) << 14;
    pts_num |= (static_cast<uint64_t>(buffer[3]) & 0xFFULL) << 7;
    pts_num |= (static_cast<uint64_t>(buffer[4]) & 0xFEULL) >> 1;
    return pts_num;
}

// 根据 PTS 差，计算时间差（秒），处理 33 位回绕
double ModTsFile::getTimeDiff(uint64_t start_pts, uint64_t end_pts) const {
    int64_t diff = static_cast<int64_t>((end_pts + kPtsModU - start_pts % kPtsModU) % kPtsModU);
    if (diff > kPtsMod / 2) {
        diff -= kPtsMod;
    }
    return static_cast<double>(diff) / 90000.0;
}

// 依照 PAT 对 pmt list 进行整理，删除 PAT 中不存在的 PMT
void ModTsFile::refreshPmtPidList() {
    if (pat_ == nullptr) {
        return;
    }
    std::vector<int> pat_pmt_pid_list;
    for (const auto& program : pat_->program) {
        pat_pmt_pid_list.push_back(static_cast<int>(program.network_program_map_PID));
    }

    pmt_pair_list_.erase(
        std::remove_if(pmt_pair_list_.begin(), pmt_pair_list_.end(),
                       [&](const std::pair<int, std::unique_ptr<TsPMT>>& item) {
                           return std::find(pat_pmt_pid_list.begin(), pat_pmt_pid_list.end(), item.first) ==
                                  pat_pmt_pid_list.end();
                       }),
        pmt_pair_list_.end());
}

bool ModTsFile::isPmtPacket(const int pid) const {
    if (pat_ != nullptr) {
        for (const auto& program : pat_->program) {
            if (pid == static_cast<int>(program.network_program_map_PID)) {
                return true;
            }
        }
    }
    return false;
}

uint8_t ModTsFile::getStreamTypeByPid(const int pid) const {
    for (const auto& pmt_pair : pmt_pair_list_) {
        const auto& pmt = pmt_pair.second;
        if (pmt != nullptr) {
            for (const auto& stream : pmt->PMT_Stream) {
                if (pid == static_cast<int>(stream.elementary_PID)) {
                    return stream.stream_type;
                }
            }
        }
    }
    return 0;
}

bool ModTsFile::isAudioPacket(const int pid) const {
    if (pat_ == nullptr || isPmtPacket(pid)) {
        return false;
    }
    uint8_t type = getStreamTypeByPid(pid);
    return (type != 0) && isAudioStream(type);
}

bool ModTsFile::isVideoPacket(const int pid) const {
    if (pat_ == nullptr || isPmtPacket(pid)) {
        return false;
    }
    uint8_t type = getStreamTypeByPid(pid);
    return (type != 0) && isVideoStream(type);
}

bool ModTsFile::hasPmtNodeFromList(const int pid) const {
    for (const auto& pmt_pair : pmt_pair_list_) {
        if (pid == pmt_pair.first) {
            return true;
        }
    }
    return false;
}

bool ModTsFile::refreshPmtNodeIntoList(const int pid, std::unique_ptr<TsPMT> pmt) {
    for (auto& pmt_pair : pmt_pair_list_) {
        if (pid == pmt_pair.first) {
            pmt_pair.second = std::move(pmt);
            return true;
        }
    }
    return false;
}

bool ModTsFile::isVideoStream(uint8_t streamType) {
    switch (streamType) {
        case STREAMTYPE_11172_VIDEO:
        case STREAMTYPE_13818_VIDEO:
        case STREAMTYPE_H264_VIDEO:
        case STREAMTYPE_AVS_VIDEO:
        case STREAMTYPE_AVS2_VIDEO:
        case STREAMTYPE_AVS3_VIDEO:
        case STREAMTYPE_HEVC_VIDEO:
            return true;
        default:
            return false;
    }
}

bool ModTsFile::isAudioStream(uint8_t streamType) {
    switch (streamType) {
        case STREAMTYPE_11172_AUDIO:
        case STREAMTYPE_13818_AUDIO:
        case STREAMTYPE_AC3_AUDIO:
        case STREAMTYPE_AAC_AUDIO:
        case STREAMTYPE_MPEG4_AUDIO:
            return true;
        default:
            return false;
    }
}

// 检查是否有 pattern 指定了该 PID（用于 PID 直接匹配模式）
bool ModTsFile::hasPidPattern(const int pid) const {
    for (const auto& pattern : pts_pattern_list_) {
        if (pattern->target_pid >= 0 && pattern->target_pid == pid) {
            return true;
        }
    }
    for (const auto& pattern : loss_repeat_list_) {
        if (pattern->target_pid >= 0 && pattern->target_pid == pid) {
            return true;
        }
    }
    for (const auto& pattern : ts_err_list_) {
        if (pattern->target_pid >= 0 && pattern->target_pid == pid) {
            return true;
        }
    }
    return false;
}

bool ModTsFile::rollPercent(double percent) {
    if (percent <= 0.0) {
        return false;
    }
    if (percent >= 100.0) {
        return true;
    }
    std::uniform_real_distribution<double> dist(0.0, 100.0);
    return dist(rng_) < percent;
}

// 返回-1，代表删除，返回0，代表不变，返回1，代表重复（多个 pattern 独立累计，删除优先）
int ModTsFile::shouldDeleteThisPack(Media media_type, int pid) {
    if (loss_repeat_list_.empty()) {
        return 0;
    }

    bool do_delete = false;
    bool do_repeat = false;

    for (auto iter = loss_repeat_list_.begin(); iter != loss_repeat_list_.end(); ) {
        FuncPattern* pattern = iter->get();
        if (patternExpired(pattern, cur_time_)) {
            Log::debug(__FILE__, __LINE__, "At sec %.3f, loss/repeat pattern overtime, remove", cur_time_);
            iter = loss_repeat_list_.erase(iter);
            continue;
        }
        if (patternMatches(pattern, media_type, pid) && patternInWindow(pattern, cur_time_)) {
            if (pattern->pts_func == PtsFunc::loss) {
                if (rollPercent(static_cast<double>(pattern->pts_base))) {
                    do_delete = true;
                }
            } else if (pattern->pts_func == PtsFunc::repeate) {
                if (rollPercent(static_cast<double>(pattern->pts_base))) {
                    do_repeat = true;
                }
            } else if (pattern->pts_func == PtsFunc::pat_delete) {
                if (pid == 0) {
                    do_delete = true;
                }
            } else if (pattern->pts_func == PtsFunc::pmt_delete) {
                if (isPmtPacket(pid)) {
                    do_delete = true;
                }
            }
        }
        ++iter;
    }

    if (do_delete) {
        return -1;
    }
    if (do_repeat) {
        return 1;
    }
    return 0;
}

// 查看是否需要填充空包
// null 语义：在匹配时间窗内把包原地替换为标准空包；pts_base 为 0 或 100 时总是替换，1..99 时按百分比概率替换
bool ModTsFile::shouldFillWithNull(Media media_type, int pid) {
    if (ts_err_list_.empty()) {
        return false;
    }
    for (auto iter = ts_err_list_.begin(); iter != ts_err_list_.end(); ) {
        FuncPattern* pattern = iter->get();
        if (patternExpired(pattern, cur_time_)) {
            Log::debug(__FILE__, __LINE__, "At sec %.3f, null pattern overtime, remove", cur_time_);
            iter = ts_err_list_.erase(iter);
            continue;
        }
        if (patternMatches(pattern, media_type, pid) && patternInWindow(pattern, cur_time_) &&
            pattern->pts_func == PtsFunc::null) {
            if (rollPercent(static_cast<double>(pattern->pts_base))) {
                return true;
            }
        }
        ++iter;
    }
    return false;
}

// 从头开始写空包（标准空包 PID 为 0x1FFF，payload 填 0xFF）
void ModTsFile::writeNullPack(char* payload, int buffer_length) {
    if (payload == nullptr || buffer_length < TS_PACKET_LENGTH) {
        return;
    }
    null_pack_cnt++;
    Log::debug(__FILE__, __LINE__, "Write null pack #%" PRId64, static_cast<int64_t>(null_pack_cnt));

    uint8_t* p = reinterpret_cast<uint8_t*>(payload);
    p[0] = 0x47;  // sync_byte
    p[1] = 0x1F;  // PID 高 5 位（0x1FFF 的高 5 位）
    p[2] = 0xFF;  // PID 低 8 位
    p[3] = 0x10;  // adaptation_field_control=0x01（仅负载），continuity_counter=0
    std::memset(p + 4, 0xFF, TS_PACKET_LENGTH - 4);
}

// 写出单个数据包：按 PID 应用重复包导致的 CC 偏移
bool ModTsFile::writePacket(uint8_t* pkt) {
    int pid = static_cast<int>(((pkt[1] & 0x1F) << 8) | pkt[2]);
    if (pid != NULL_PID) {
        auto it = cc_shift_.find(pid);
        if (it != cc_shift_.end() && it->second != 0) {
            uint8_t cc = static_cast<uint8_t>((pkt[3] & 0x0F) + it->second) & 0x0F;
            pkt[3] = static_cast<uint8_t>((pkt[3] & 0xF0) | cc);
        }
    }
    return writeOutput(pkt);
}

bool ModTsFile::writeOutput(const uint8_t* pkt) {
    file_out_.write(reinterpret_cast<const char*>(pkt), TS_PACKET_LENGTH);
    if (!file_out_) {
        Log::error(__FILE__, __LINE__, "Failed to write output packet");
        return false;
    }
    write_packet_cnt++;
    return true;
}
