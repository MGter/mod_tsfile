#include "parse_json.h"
#include "common/Log.h"
#include <cinttypes>
#include <cmath>
#include <limits>

namespace {

const int64_t kMaxPtsTicks = (1LL << 33);  // 33 位 PTS 周期，共 2^33 个 tick

bool ParsePtsBase(const rapidjson::Value& value, PtsFunc func, int64_t& pts_base, double& mult_factor){
    if(!value.IsNumber()){
        Log::error(__FILE__, __LINE__, "'pts_base' must be a number.");
        return false;
    }

    if(value.IsInt64()){
        pts_base = value.GetInt64();
        mult_factor = static_cast<double>(pts_base);
    }
    else if(value.IsDouble()){
        double d = value.GetDouble();
        if(!std::isfinite(d)){
            Log::error(__FILE__, __LINE__, "'pts_base' must be a finite number.");
            return false;
        }
        if(func == PtsFunc::mult){
            // mult 允许小数倍率，例如 0.6 / 1.2
            mult_factor = d;
            pts_base = 0;
    }
        else{
            Log::error(__FILE__, __LINE__, "'pts_base' must be an integer for func '%s'.",
                       PtsFuncToStr(func).c_str());
            return false;
        }
    }
    else{
        Log::error(__FILE__, __LINE__, "'pts_base' must be an integer or a floating point number.");
        return false;
    }

    switch(func){
    case PtsFunc::mult:
        if(!(mult_factor > 0.0 && mult_factor <= 100.0)){
            Log::error(__FILE__, __LINE__, "'pts_base' (mult factor) must be in (0, 100], got %g.", mult_factor);
            return false;
        }
        break;
    case PtsFunc::loss:
    case PtsFunc::repeate:
    case PtsFunc::null:
        if(pts_base < 0 || pts_base > 100){
            Log::error(__FILE__, __LINE__, "'pts_base' (percentage) must be in [0, 100] for func '%s', got %" PRId64 ".",
                       PtsFuncToStr(func).c_str(), pts_base);
            return false;
        }
        break;
    case PtsFunc::add:
    case PtsFunc::minus:
    case PtsFunc::sin:
    case PtsFunc::pulse:
        if(pts_base < -kMaxPtsTicks || pts_base > kMaxPtsTicks){
            Log::error(__FILE__, __LINE__, "'pts_base' out of range for func '%s' (allowed +/- %" PRId64 ").",
                       PtsFuncToStr(func).c_str(), kMaxPtsTicks);
            return false;
        }
        break;
    default:
        // cut / pat_delete / pmt_delete 不使用 pts_base，仅要求是数字
        break;
    }
    return true;
}

}  // namespace

bool FuncPattern::parseJson(const rapidjson::Value& pattern) {
    if (!pattern.IsObject()) {
        Log::error(__FILE__, __LINE__, "Invalid pattern format: a JSON object is required.");
        return false;
    }

    if (!pattern.HasMember("start_sec") || !pattern["start_sec"].IsInt()) {
        Log::error(__FILE__, __LINE__, "Missing or invalid 'start_sec' value (integer >= -1).");
        return false;
    }
    start_sec = pattern["start_sec"].GetInt();
    if(start_sec < -1){
        Log::error(__FILE__, __LINE__, "'start_sec' must be >= -1, got %d.", start_sec);
        return false;
    }

    if (!pattern.HasMember("end_sec") || !pattern["end_sec"].IsInt()) {
        Log::error(__FILE__, __LINE__, "Missing or invalid 'end_sec' value (integer >= -1).");
        return false;
    }
    end_sec = pattern["end_sec"].GetInt();
    if(end_sec < -1){
        Log::error(__FILE__, __LINE__, "'end_sec' must be >= -1 (-1 means no upper bound), got %d.", end_sec);
        return false;
    }
    if(start_sec >= 0 && end_sec >= 0 && start_sec > end_sec){
        Log::error(__FILE__, __LINE__, "'start_sec' (%d) must be <= 'end_sec' (%d).", start_sec, end_sec);
        return false;
    }

    // 解析可选的 pid 字段，指定后使用 PID 直接匹配（0..8191）
    bool has_pid = false;
    if (pattern.HasMember("pid")) {
        if (!pattern["pid"].IsInt()) {
            Log::error(__FILE__, __LINE__, "'pid' must be an integer in [0, 8191].");
            return false;
        }
        target_pid = pattern["pid"].GetInt();
        if (target_pid < 0 || target_pid > 0x1FFF) {
            Log::error(__FILE__, __LINE__, "'pid' out of range [0, 8191], got %d.", target_pid);
            return false;
        }
        has_pid = true;
    }

    if (!pattern.HasMember("media")) {
        // 未指定 media 时：有 pid 则默认 all（PID 模式下 media 不参与匹配）
        if (!has_pid) {
            Log::error(__FILE__, __LINE__, "Missing 'media' value (or specify 'pid'). Valid values: %s.",
                       ValidMediaNames().c_str());
            return false;
        }
        media = Media::all;
    }
    else {
        if (!pattern["media"].IsString()) {
            Log::error(__FILE__, __LINE__, "'media' must be a string. Valid values: %s.",
                       ValidMediaNames().c_str());
            return false;
        }
        if (!ParseMediaString(pattern["media"].GetString(), media)) {
            Log::error(__FILE__, __LINE__, "Invalid 'media' value '%s'. Valid values: %s.",
                       pattern["media"].GetString(), ValidMediaNames().c_str());
            return false;
        }
    }

    if (!pattern.HasMember("func") || !pattern["func"].IsString()) {
        Log::error(__FILE__, __LINE__, "Missing or invalid 'func' value. Valid values: %s.",
                   ValidPtsFuncNames().c_str());
        return false;
    }
    pts_func = StrToPtsFunc(pattern["func"].GetString());
    if (pts_func == PtsFunc::others) {
        Log::error(__FILE__, __LINE__, "Unknown 'func' value '%s'. Valid values: %s.",
                   pattern["func"].GetString(), ValidPtsFuncNames().c_str());
        return false;
    }

    if (!pattern.HasMember("pts_base")) {
        Log::error(__FILE__, __LINE__, "Missing 'pts_base' value.");
        return false;
    }
    if (!ParsePtsBase(pattern["pts_base"], pts_func, pts_base, mult_factor)) {
        return false;
    }

    Log::debug(__FILE__, __LINE__, "parsed pattern: start=%d end=%d media=%s func=%s pts_base=%.3f mult_factor=%.3f pid=%d",
               start_sec, end_sec, MediaToStr(media).c_str(), PtsFuncToStr(pts_func).c_str(),
               static_cast<double>(pts_base), mult_factor, target_pid);
    return true;
}

void FuncPattern::printPattern() const {
    std::cout << "\tstart_sec: "    << start_sec << std::endl;
    std::cout << "\tend_sec: "      << end_sec << std::endl;
    std::cout << "\tmedia: "        << MediaToStr(media) << std::endl;
    std::cout << "\tpts_func: "     << PtsFuncToStr(pts_func) << std::endl;
    std::cout << "\tpts_base: "     << pts_base << std::endl;
    std::cout << "\tmult_factor: "  << mult_factor << std::endl;
    std::cout << "\ttarget_pid: "   << target_pid << std::endl;
}

bool TaskParam::parseJson(const rapidjson::Value& task_param) {
    if (!task_param.IsObject()) {
        Log::error(__FILE__, __LINE__, "Invalid task_param format: a JSON object is required.");
        return false;
    }

    if (!task_param.HasMember("id") || !task_param["id"].IsInt()) {
        Log::error(__FILE__, __LINE__, "Missing or invalid 'id' value.");
        return false;
    }
    id = task_param["id"].GetInt();

    if (!task_param.HasMember("input_file") || !task_param["input_file"].IsString() ||
        task_param["input_file"].GetStringLength() == 0) {
        Log::error(__FILE__, __LINE__, "Missing or invalid 'input_file' value (non-empty string required).");
        return false;
    }
    input_file = task_param["input_file"].GetString();

    if (!task_param.HasMember("output_file") || !task_param["output_file"].IsString() ||
        task_param["output_file"].GetStringLength() == 0) {
        Log::error(__FILE__, __LINE__, "Missing or invalid 'output_file' value (non-empty string required).");
        return false;
    }
    output_file = task_param["output_file"].GetString();

    if (!task_param.HasMember("pattern") || !task_param["pattern"].IsArray()) {
        Log::error(__FILE__, __LINE__, "Missing or invalid 'pattern' value (array required).");
        return false;
    }

    const rapidjson::Value& patternArray = task_param["pattern"];
    int cut_count = 0;
    for (rapidjson::SizeType i = 0; i < patternArray.Size(); i++) {
        std::unique_ptr<FuncPattern> pattern(new FuncPattern());
        if (!pattern->parseJson(patternArray[i])) {
            Log::error(__FILE__, __LINE__, "Failed to parse pattern[%u] of task id %d.", i, id);
            func_pattern.clear();
            return false;
        }
        if (pattern->pts_func == PtsFunc::cut && ++cut_count > 1) {
            Log::error(__FILE__, __LINE__, "Task id %d defines more than one 'cut' pattern; only one cut is supported.", id);
            func_pattern.clear();
            return false;
        }
        func_pattern.push_back(std::move(pattern));
    }

    Log::debug(__FILE__, __LINE__, "parsed task id %d: %s -> %s, %zu patterns",
               id, input_file.c_str(), output_file.c_str(), func_pattern.size());
    return true;
}

void TaskParam::printTaskParam() const {
    std::cout << "task_param id: " << id << std::endl;
    std::cout << "input file is: " << input_file << std::endl;
    std::cout << "output file is: " << output_file << std::endl;
    for(const auto& pattern : func_pattern){
        std::cout << "pattern: " << std::endl;
        pattern->printPattern();
    }
}

std::string PtsFuncToStr(PtsFunc pts_func){
    switch (pts_func)
    {
    case PtsFunc::add:        return "add";
    case PtsFunc::minus:      return "minus";
    case PtsFunc::mult:       return "mult";
    case PtsFunc::sin:        return "sin";
    case PtsFunc::pulse:      return "pulse";
    case PtsFunc::loss:       return "loss";
    case PtsFunc::repeate:    return "repeate";
    case PtsFunc::cut:        return "cut";
    case PtsFunc::null:       return "null";
    case PtsFunc::pat_delete: return "pat_delete";
    case PtsFunc::pmt_delete: return "pmt_delete";
    default:                  return "others";
    }
}

PtsFunc StrToPtsFunc(const std::string& string) {
    static const std::map<std::string, PtsFunc> stringToEnum {
        {"add", PtsFunc::add},
        {"minus", PtsFunc::minus},
        {"mult", PtsFunc::mult},
        {"sin", PtsFunc::sin},
        {"pulse", PtsFunc::pulse},
        {"loss", PtsFunc::loss},
        {"repeate", PtsFunc::repeate},
        {"cut", PtsFunc::cut},
        {"null", PtsFunc::null},
        {"pat_delete", PtsFunc::pat_delete},
        {"pmt_delete", PtsFunc::pmt_delete}
    };

    auto it = stringToEnum.find(string);
    if (it != stringToEnum.end()) {
        return it->second;
    }
    return PtsFunc::others;
}

std::string ValidPtsFuncNames() {
    return "add, minus, mult, sin, pulse, loss, repeate, cut, null, pat_delete, pmt_delete";
}

std::string MediaToStr(Media media) {
    switch (media) {
        case Media::all:    return "all";
        case Media::audio:  return "audio";
        case Media::video:  return "video";
        case Media::others: return "others";
        default:            return "unknown";
    }
}

Media StrToMedia(const std::string& string) {
    Media media = Media::others;
    ParseMediaString(string, media);
    return media;
}

bool ParseMediaString(const std::string& string, Media& media) {
    if (string == "all") {
        media = Media::all;
    } else if (string == "audio") {
        media = Media::audio;
    } else if (string == "video") {
        media = Media::video;
    } else if (string == "others") {
        media = Media::others;
    } else {
        return false;
    }
    return true;
}

std::string ValidMediaNames() {
    return "all, audio, video, others";
}
