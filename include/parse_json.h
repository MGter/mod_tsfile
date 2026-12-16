#ifndef __PARSE_JSON_H_
#define __PARSE_JSON_H_
#include <iostream>
#include <string>
#include <vector>
#include <map>
#include <cmath>
#include <cstdint>
#include <memory>
#include <rapidjson/rapidjson.h>
#include <rapidjson/document.h>

enum class PtsFunc{
    cut,
    add,
    minus,
    sin,
    pulse,
    mult,
    loss,
    repeate,
    null,
    pat_delete,
    pmt_delete,
    others
};

enum class Media{
    all,
    audio,
    video,
    others
};

class FuncPattern
{
public:
    FuncPattern(){
        start_sec  = -1;
        end_sec = -1;
        media = Media::all;
        pts_func = PtsFunc::others;
        pts_base = 0;
        mult_factor = 1.0;
        target_pid = -1;  // -1 表示使用 media 匹配，0..8191 表示直接按 PID 匹配
    }
    int start_sec;
    int end_sec;
    Media media;
    PtsFunc pts_func;
    int64_t pts_base;    // 整数基准值：add/minus/sin/pulse 为 tick；loss/repeate/null 为百分比
    double mult_factor;  // mult 专用倍率，用 double 保存以避免大 tick 精度丢失
    int target_pid;      // 直接指定 PID，-1 表示不使用
public:
    bool parseJson(const rapidjson::Value& pattern);
    void printPattern() const;
};

class TaskParam{
public:
    int id;
    std::string input_file;
    std::string output_file;
    std::vector<std::unique_ptr<FuncPattern>> func_pattern;
public:
    TaskParam(){
        id = 0;
        input_file = "";
        output_file = "";
    }
    bool parseJson(const rapidjson::Value& TaskParam);
    void printTaskParam() const;
};

std::string PtsFuncToStr(PtsFunc pts_func);
PtsFunc StrToPtsFunc(const std::string& string);
std::string MediaToStr(Media media);
Media StrToMedia(const std::string& string);
// 严格解析 media 字符串，未知值返回 false
bool ParseMediaString(const std::string& string, Media& media);
// 返回合法的 func / media 取值列表（用于错误提示）
std::string ValidPtsFuncNames();
std::string ValidMediaNames();


#endif //__PARSE_JSON_H_
