#include "common/Tool.h"
#include <cstring>
#if defined(_WIN32)
#include <direct.h>
#endif

namespace {

bool getLocalTime(std::time_t now, std::tm& out) {
#if defined(_WIN32)
    return localtime_s(&out, &now) == 0;
#else
    return localtime_r(&now, &out) != nullptr;
#endif
}

}  // namespace

void getCurrentTime(std::string& timeString) {
    std::time_t now = std::time(nullptr);
    std::tm timeinfo;
    char buffer[80];

    if (!getLocalTime(now, timeinfo)) {
        timeString.clear();
        return;
    }
    if (std::strftime(buffer, sizeof(buffer), "%Y-%m-%d %H:%M:%S", &timeinfo) == 0) {
        timeString.clear();
        return;
    }
    timeString = buffer;
}

bool directoryExists(const std::string& path) {
    if (path.empty()) {
        return false;
    }
    struct stat info;
    if (stat(path.c_str(), &info) != 0) {
        return false;
    }
#if defined(_WIN32)
    return (info.st_mode & _S_IFDIR) != 0;
#else
    return S_ISDIR(info.st_mode) != 0;
#endif
}

bool createDirectory(const std::string& path) {
    if (path.empty()) {
        return false;
    }
    if (directoryExists(path)) {
        return true;
    }

    std::string normalized = path;
    while (normalized.size() > 1 && (normalized.back() == '/' || normalized.back() == '\\')) {
        normalized.pop_back();
    }

    size_t pos = normalized.find_last_of("/\\");
    if (pos != std::string::npos && pos > 0) {
        std::string parent = normalized.substr(0, pos);
        if (!parent.empty() && !directoryExists(parent)) {
            if (!createDirectory(parent)) {
                return false;
            }
        }
    }

#if defined(_WIN32)
    int ret = _mkdir(normalized.c_str());
#else
    int ret = mkdir(normalized.c_str(), 0755);
#endif
    if (ret == 0) {
        return true;
    }
    // 可能是并发创建或已存在
    return directoryExists(normalized);
}
