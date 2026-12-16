#include <iostream>
#include <cstdio>
#include <ctime>
#include <vector>
#include <sstream>
#include <iomanip>
#include <chrono>
#include "common/Tool.h"
#include "common/Log.h"

LogLevel Log::m_logLevel = INFO;
std::string Log::m_logPath = "./log";
std::ofstream Log::m_logFile;
std::mutex Log::m_mutex;
bool Log::m_warnedNoFile = false;

namespace {

bool getLocalTime(std::time_t now, std::tm& out) {
#if defined(_WIN32)
    return localtime_s(&out, &now) == 0;
#else
    return localtime_r(&now, &out) != nullptr;
#endif
}

std::string formatMessage(const char* format, va_list args) {
    va_list copy;
    va_copy(copy, args);
    int needed = std::vsnprintf(nullptr, 0, format, copy);
    va_end(copy);
    if (needed <= 0) {
        return std::string();
    }
    std::vector<char> buffer(static_cast<size_t>(needed) + 1, '\0');
    std::vsnprintf(buffer.data(), buffer.size(), format, args);
    return std::string(buffer.data());
}

std::string joinPath(const std::string& base, const std::string& child) {
    if (base.empty()) {
        return child;
    }
    char last = base[base.size() - 1];
    if (last == '/' || last == '\\') {
        return base + child;
    }
    return base + "/" + child;
}

}  // namespace

bool Log::initLogLevel(LogLevel level, const std::string& logPath) {
    std::lock_guard<std::mutex> locker(m_mutex);
    Log::setLogLevel(level);
    Log::setLogPath(logPath);
    Log::m_warnedNoFile = false;
    return Log::createLogFile();
}

void Log::setLogLevel(LogLevel level) {
    m_logLevel = level;
}

void Log::setLogPath(const std::string& logPath) {
    m_logPath = logPath;
}

bool Log::isLogFileOpen() {
    std::lock_guard<std::mutex> locker(m_mutex);
    return m_logFile.is_open();
}

void Log::vlog(LogLevel level, const char* tag, const char* file, int line,
               const char* format, va_list args) {
    if (static_cast<int>(m_logLevel) > static_cast<int>(level)) {
        return;
    }

    std::string timeString;
    getCurrentTime(timeString);
    std::string message = formatMessage(format, args);
    std::string logLine = "[" + timeString + "][" + tag + "][" + file + ":" +
                          std::to_string(line) + "] " + message + "\n";

    writeLog(logLine, level >= WARNING);

    if (level == ERROR) {
        // 致命错误同时输出到 stderr，保证终端可见
        std::cerr << "[" << tag << "][" << file << ":" << line << "] " << message << std::endl;
    }
}

void Log::debug(const char* file, const int line, const char* format, ...) {
    va_list args;
    va_start(args, format);
    vlog(DEBUG, "DEBUG", file, line, format, args);
    va_end(args);
}

void Log::info(const char* file, const int line, const char* format, ...) {
    va_list args;
    va_start(args, format);
    vlog(INFO, "INFO", file, line, format, args);
    va_end(args);
}

void Log::warning(const char* file, const int line, const char* format, ...) {
    va_list args;
    va_start(args, format);
    vlog(WARNING, "WARNING", file, line, format, args);
    va_end(args);
}

void Log::error(const char* file, const int line, const char* format, ...) {
    va_list args;
    va_start(args, format);
    vlog(ERROR, "ERROR", file, line, format, args);
    va_end(args);
}

// 调用方需持有 m_mutex（由 initLogLevel 持有）
bool Log::createLogFile() {
    std::time_t now = std::chrono::system_clock::to_time_t(std::chrono::system_clock::now());
    std::tm timeInfo;
    if (!getLocalTime(now, timeInfo)) {
        std::cerr << "Failed to get local time for log file" << std::endl;
        return false;
    }
    std::ostringstream oss;
    oss << std::put_time(&timeInfo, "%Y%m");
    std::string monthDir = oss.str();

    if (!directoryExists(m_logPath)) {
        if (!createDirectory(m_logPath)) {
            std::cerr << "Failed to create log directory: " << m_logPath << std::endl;
            return false;
        }
    }

    std::string logDir = joinPath(m_logPath, monthDir);
    if (!directoryExists(logDir)) {
        if (!createDirectory(logDir)) {
            std::cerr << "Failed to create log directory: " << logDir << std::endl;
            return false;
        }
    }

    std::string logFilename = joinPath(logDir, monthDir + ".log");

    if (m_logFile.is_open()) {
        m_logFile.close();
    }

    m_logFile.open(logFilename.c_str(), std::ios_base::app);
    if (!m_logFile.is_open()) {
        std::cerr << "Failed to open the logfile: " << logFilename << std::endl;
        return false;
    }
    return true;
}

void Log::closeLogFile() {
    std::lock_guard<std::mutex> locker(m_mutex);
    if (m_logFile.is_open()) {
        m_logFile.close();
    }
}

void Log::writeLog(const std::string& logLine, bool flush) {
    std::lock_guard<std::mutex> locker(m_mutex);
    if (!m_logFile.is_open()) {
        // 不再递归重试创建，只提示一次并丢弃，避免栈溢出
        if (!m_warnedNoFile) {
            m_warnedNoFile = true;
            std::cerr << "[Log] Log file is not open; log messages will be dropped." << std::endl;
        }
        return;
    }
    m_logFile << logLine;
    if (flush) {
        m_logFile.flush();
    }
}
