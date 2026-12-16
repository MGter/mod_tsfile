#ifndef _MOD_TS_FILE_H_
#define _MOD_TS_FILE_H_

#include <iostream>
#include <fstream>
#include <vector>
#include <string>
#include <cstring>
#include <thread>
#include <atomic>
#include <utility>
#include <cstdint>
#include <ctime>
#include <cstdlib>
#include <algorithm>
#include <memory>
#include <map>
#include <set>
#include <random>
#include "parse_json.h"

#define STREAMTYPE_11172_VIDEO 0x01
#define STREAMTYPE_13818_VIDEO 0x02
#define STREAMTYPE_11172_AUDIO 0x03
#define STREAMTYPE_13818_AUDIO 0x04
#define STREAMTYPE_13818_PRIVATE 0x05
#define STREAMTYPE_13818_PES_PRIVATE 0x06
#define STREAMTYPE_13522_MHPEG 0x07
#define STREAMTYPE_13818_DSMCC 0x08
#define STREAMTYPE_ITU_222_1 0x09
#define STREAMTYPE_13818_A 0x0a
#define STREAMTYPE_13818_B 0x0b
#define STREAMTYPE_13818_C 0x0c
#define STREAMTYPE_13818_D 0x0d
#define STREAMTYPE_13818_AUX 0x0e
#define STREAMTYPE_AAC_AUDIO 0x0f
#define STREAMTYPE_MPEG4_AUDIO 0x11
#define STREAMTYPE_H264_VIDEO 0x1b
#define STREAMTYPE_AVS_VIDEO 0x42
#define STREAMTYPE_AVS2_VIDEO 0xD2
#define STREAMTYPE_AVS3_VIDEO 0xD4
#define STREAMTYPE_AC3_AUDIO 0x81
#define STREAMTYPE_DTS_AUDIO 0x82
#define TS_PACKET_LENGTH 188
#define STREAMTYPE_HEVC_VIDEO 0x24

#define STREAM_ID_PROGRAM_STREAM_MAP  0xbc
#define STREAM_ID_PRIVATE_STREAM_1    0xbd
#define STREAM_ID_PADDING_STREAM      0xbe
#define STREAM_ID_PRIVATE_STREAM_2    0xbf
#define STREAM_ID_ECM_STREAM          0xf0
#define STREAM_ID_EMM_STREAM          0xf1
#define STREAM_ID_DSMCC_STREAM        0xf2
#define STREAM_ID_13522_STREAM        0xf3
#define STREAM_ID_H222_A_STREAM       0xf4
#define STREAM_ID_H222_B_STREAM       0xf5
#define STREAM_ID_H222_C_STREAM       0xf6
#define STREAM_ID_H222_D_STREAM       0xf7
#define STREAM_ID_H222_E_STREAM       0xf8
#define STREAM_ID_ANCILLARY_STREAM    0xf9
#define STREAM_ID_PROGRAM_STREAM_DIRECTORY  0xff

#define NULL_PID 0x1FFF

/*------------------------------- Base Struct -------------------------------*/
typedef struct TsPacketHeader
{
    unsigned sync_byte                      : 8; //同步字节, 固定0x47,表示后面的是一个TS分组
    unsigned transport_error_indicator      : 1; //传输误码指示
    unsigned payload_unit_start_indicator   : 1; //有效荷载单元起始指示
    unsigned transport_priority             : 1; //传输优先, 1表示高优先级,传输机制可能用到，解码用不着
    unsigned pid                            : 13; //PID, PAT_pid = 0
    unsigned transport_scrambling_control   : 2; //传输加扰控制
    unsigned adaption_field_control         : 2; //自适应控制: 01仅含有效负载, 10仅含调整字段, 11含有调整字段和有效负载。00解码器不进行处理
    unsigned continuity_counter             : 4; //连续计数，4 bits，range:0-15
} TsPacketHeader;    //32 bits, 4 bytes

typedef struct Program{
    unsigned program_number                 :16;    // 节目号
    unsigned reserved                       :3;
    unsigned network_program_map_PID        :13;    // 节目映射表的pid
}Program;

typedef struct TsPAT{
    unsigned table_id                       :8;    // 8 bit
    unsigned section_syntax_indicator       :1;    // 1 bit
    unsigned zero                           :1;    // 1 bit
    unsigned reserved_1                     :2;
    unsigned section_length                 :12;
    unsigned transport_stream_id            :16;
    unsigned reserved_2                     :2;
    unsigned version_number                 :5;
    unsigned current_next_indicator         :1;
    unsigned section_number                 :8;
    unsigned last_section_number            :8;
    std::vector<Program> program;           // 4 byte
    unsigned reserved_3                     :3;
    unsigned network_PID                    :13;
    unsigned CRC_32                         :32;
public:
    static std::unique_ptr<TsPAT> parsePAT(const uint8_t* buffer, int buffer_length);
}TsPAT;

typedef struct TsPmtStream
{
    unsigned stream_type     : 8; // 指示特定PID的节目元素包的类型。该处PID由elementary PID指定
    unsigned elementary_PID  : 13; // 该域指示TS包的PID值。这些TS包含有相关的节目元素
    unsigned ES_info_length  : 12; // 前两位bit为00。该域指示跟随其后的描述相关节目元素的byte数
    std::vector<uint8_t> descriptor; // ES_info 原始描述符字节（TLV）
} TS_PMT_Stream;

typedef struct TsPMT
{
    unsigned table_id                       : 8; // 固定为0x02，表示PMT表
    unsigned section_syntax_indicator       : 1; // 固定为0x01
    unsigned zero                           : 1; // 0x00
    unsigned reserved_1                     : 2; // 0x03
    unsigned section_length                 : 12; // 首先两位bit置为00，它指示段的byte数，由段长度域开始，包含CRC
    unsigned program_number                 : 16; // 指出该节目对应于可应用的Program map PID
    unsigned reserved_2                     : 2; // 0x03
    unsigned version_number                 : 5; // 指出TS流中Program map section的版本号
    unsigned current_next_indicator         : 1; // 当该位置1时，当前传送的Program map section可用
    // 当该位置0时，指示当前传送的Program map section不可用，下一个TS流的Program map section有效
    unsigned section_number                 : 8; // 固定为0x00
    unsigned last_section_number            : 8; // 固定为0x00
    unsigned reserved_3                     : 3; // 0x07
    unsigned PCR_PID                        : 13; // 指明TS包的PID值，该TS包含有PCR域，
    // 该PCR值对应于由节目号指定的对应节目，如果对于私有数据流的节目定义与PCR无关，这个域的值将为0x1FFF。
    unsigned reserved_4                     : 4; // 预留为0x0F
    unsigned program_info_length            : 12; // 前两位bit为00。该域指出跟随其后对节目信息的描述的byte数。
    std::vector<TsPmtStream> PMT_Stream;
    unsigned CRC_32                         : 32;
public:
    static std::unique_ptr<TsPMT> parsePMT(const uint8_t* buffer, int buffer_length);
}TsPMT;

typedef enum ModTsFileStatus{
    Running,
    Stop,
    Err
}ModTsFileStatus;

/*------------------------------- Working Func -------------------------------*/
class ModTsFile{
public:
    // 接收 unique_ptr 转移所有权
    ModTsFile(std::unique_ptr<TaskParam> task_param);

    ~ModTsFile();
    bool Start();
    void Stop();
    // 线程是否已结束
    bool Finished() const;
    // 线程是否成功结束（未出错且未被中止）
    bool Success() const;

private:
    bool arrangeParamList();

    // 线程相关
    void doParsing();
    void threadDeinit();
    ModTsFileStatus threadRunning();
    ModTsFileStatus processPayloadPacket(Media media_type, int pid, int payload_pos,
                                         bool pusi, int& loss_repeat_ans);
    std::vector<std::vector<uint8_t>> extractPsiSections(int pid, int payload_start, bool pusi);

    /*----------------------------解析------------------------------*/
    // 找到就返回pts/dts的相对位置的position_pair，注意是相对位置，从buffer的起始位置开始算
    // 返回 {0,0} 表示无合法 PTS/DTS 或长度不足
    std::pair<unsigned, unsigned> findPtsfromPes(const uint8_t* buffer, int buffer_length);

    /*----------------------------时间相关------------------------------*/
    // 从两个 PTS 中获得时间差（秒），处理 33 位回绕
    double getTimeDiff(uint64_t start_pts, uint64_t end_pts) const;
    // 将匹配的 pattern 叠加，获得当前时间节点的 pts 修改量
    int64_t getPtsChange(Media media_type, int pid, uint64_t cur_pts);
    // 返回-1，代表删除，返回0，代表不变，返回1，代表重复
    int shouldDeleteThisPack(Media media_type, int pid);
    // 查找此处是否需要填充空包
    bool shouldFillWithNull(Media media_type, int pid);
    // 0~100 百分比判定
    bool rollPercent(double percent);
    // 修改PTS（prefix_bits: 0x2=仅PTS，0x3=PTS+DTS 中的 PTS）
    bool changePTS(uint8_t* buffer, int buffer_length, int64_t pts_change, uint8_t prefix_bits = 0x2);
    // 修改DTS
    bool changeDTS(uint8_t* buffer, int buffer_length, int64_t dts_change);
    // 从buffer生成 uint64_t 的 pts
    uint64_t combinePts(const uint8_t buffer[5]) const;
    // 从 uint64_t 的 pts 写入 buffer[5]（PTS 和 DTS 格式相同，可用同一函数）
    void rewritePts(char* payload, uint64_t pts, uint8_t prefix_bits);
    void writeNullPack(char* payload, int buffer_length);
    // 写出数据包（写前按 PID 应用重复包产生的 CC 偏移）
    bool writePacket(uint8_t* pkt);
    bool writeOutput(const uint8_t* pkt);

    /*----------------------------辅助------------------------------*/
    // pmt表相关
    // 从新的pat中更新pmt列表，删除当前不再存在的pmt结构
    void refreshPmtPidList();
    bool hasPmtNodeFromList(const int pid) const;
    bool refreshPmtNodeIntoList(const int pid, std::unique_ptr<TsPMT> pmt);
    bool isPmtPacket(const int pid) const;
    bool isAudioPacket(const int pid) const;
    bool isVideoPacket(const int pid) const;
    uint8_t getStreamTypeByPid(const int pid) const;
    static bool isVideoStream(uint8_t streamType);
    static bool isAudioStream(uint8_t streamType);
    // PID 模式相关：检查是否有 pattern 指定了该 PID
    bool hasPidPattern(const int pid) const;

private:
    std::unique_ptr<TaskParam> task_param_;

    // 按类型分类参数
    std::unique_ptr<FuncPattern> cut_param_;
    std::vector<std::unique_ptr<FuncPattern>> pts_pattern_list_;        // pts 跳变的参数
    std::vector<std::unique_ptr<FuncPattern>> loss_repeat_list_;        // 重复/丢包/删除表参数列表
    std::vector<std::unique_ptr<FuncPattern>> ts_err_list_;             // 空包替换参数

    // 文件相关
    std::fstream file_in_;
    std::ofstream file_out_;

    // buffer
    uint8_t buffer[TS_PACKET_LENGTH];

    // 启动/线程相关（跨线程访问的状态均为原子变量）
    std::atomic<bool> be_started_;
    std::atomic<bool> be_success_;
    std::atomic<bool> finished_;
    std::atomic<bool> stop_requested_;
    std::thread parsing_thread_;

    // 时间相关
    bool has_start_pts_;
    uint64_t start_pts_;
    uint64_t cur_pts_;
    double cur_time_;
    double start_time_;
    double end_time_;

    // TS 解析状态
    std::unique_ptr<TsPAT> pat_;
    std::vector<std::pair<int, std::unique_ptr<TsPMT>>> pmt_pair_list_; // 随时会被更新
    std::map<int, std::vector<uint8_t>> psi_buffers_;                  // PSI section 重组缓冲
    std::set<int> psi_parse_warned_;                                   // 已告警过的 PID
    std::map<int, int> cc_shift_;                                      // 重复包导致的每 PID CC 偏移
    std::mt19937 rng_;                                                 // 每实例独立随机数引擎

    // 统计信息
    long long get_packet_cnt = 0;               // 成功读入的完整 packet 数量
    long long write_packet_cnt = 0;             // 写入的总 packet 数量
    long long repeated_pack_cnt = 0;
    long long lossed_pack_cnt = 0;
    long long cut_skipped_cnt = 0;
    long long pat_packet_cnt = 0;
    long long pmt_packet_cnt = 0;
    long long audio_pack_cnt = 0;
    long long video_pack_cnt = 0;
    long long unknown_packet_cnt = 0;
    long long null_pid_packet_cnt = 0;
    long long adaptation_only_cnt = 0;
    long long scrambled_pack_cnt = 0;
    long long null_pack_cnt = 0;
};

#endif  //_MOD_TS_FILE_H_
