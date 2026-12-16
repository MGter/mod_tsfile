#ifndef __COMMON_LOG_H_
#define __COMMON_LOG_H_

#include <string>
#include <fstream>
#include <mutex>
#include <cstdarg>

#if defined(__GNUC__) || defined(__clang__)
#define LOG_PRINTF_FORMAT(fmt_idx, arg_idx) __attribute__((format(printf, fmt_idx, arg_idx)))
#else
#define LOG_PRINTF_FORMAT(fmt_idx, arg_idx)
#endif

enum LogLevel {
    DEBUG = 0,
    INFO = 1,
    WARNING = 2,
    ERROR = 3
};

class Log {
public:
    // 初始化日志：设置级别并创建日志文件；创建失败返回 false（之后日志只输出到 stderr）
    static bool initLogLevel(LogLevel level = INFO, const std::string& logPath = "./log");
    static void setLogLevel(LogLevel level);
    static void setLogPath(const std::string& logPath);
    static void debug(const char* file, const int line, const char* format, ...) LOG_PRINTF_FORMAT(3, 4);
    static void info(const char* file, const int line, const char* format, ...) LOG_PRINTF_FORMAT(3, 4);
    static void warning(const char* file, const int line, const char* format, ...) LOG_PRINTF_FORMAT(3, 4);
    static void error(const char* file, const int line, const char* format, ...) LOG_PRINTF_FORMAT(3, 4);
    static bool isLogFileOpen();
private:
    static bool createLogFile();
    static void closeLogFile();
    static void writeLog(const std::string& logLine, bool flush);
    static void vlog(LogLevel level, const char* tag, const char* file, int line,
                     const char* format, va_list args);
private:
    static LogLevel        m_logLevel;
    static std::string     m_logPath;
    static std::ofstream   m_logFile;
    static std::mutex      m_mutex;
    static bool            m_warnedNoFile;
};


#endif //__LOG_H_
