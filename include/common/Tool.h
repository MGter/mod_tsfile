#ifndef __COMMON_TOOL_H_
#define __COMMON_TOOL_H_

#include <string>
#include <ctime>
#include <sys/stat.h>
#include <sys/types.h>

// 获取当前时间，格式 "YYYY-MM-DD HH:MM:SS"（线程安全）
void getCurrentTime(std::string& timeString);

// 判断路径是否为已存在的目录
bool directoryExists(const std::string& path);

// 递归创建目录，成功返回 true
bool createDirectory(const std::string& path);

#endif  //__COMMON_TOOL_H_
