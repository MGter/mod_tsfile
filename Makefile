# Makefile for mod_tsfile project

CXX ?= g++
CXXFLAGS ?= -std=c++11 -g -O2 -Wall -Wextra -Wformat -pthread
LDFLAGS ?= -pthread
INCLUDES = -I./include
PYTHON ?= python3

# Source files
SRCS = src/main.cpp \
       src/mod_ts_file.cpp \
       src/parse_json.cpp \
       src/common/Log.cpp \
       src/common/Tool.cpp

# Object files & dependency files
OBJS = $(SRCS:.cpp=.o)
DEPS = $(OBJS:.o=.d)

# Target
TARGET = mod_tsfile

# Default target
all: $(TARGET)

# Link
$(TARGET): $(OBJS)
	$(CXX) $(OBJS) $(LDFLAGS) -o $(TARGET)

# Compile (自动生成头文件依赖)
%.o: %.cpp
	$(CXX) $(CXXFLAGS) $(INCLUDES) -MMD -MP -c $< -o $@

-include $(DEPS)

# Clean
clean:
	rm -f $(OBJS) $(DEPS) $(TARGET)

# Run with config: make run CONF=config.json
run: $(TARGET)
	@if [ -z "$(CONF)" ]; then echo "Usage: make run CONF=<config.json>" >&2; exit 1; fi
	@if [ ! -f "$(CONF)" ]; then echo "Config file not found: $(CONF)" >&2; exit 1; fi
	./$(TARGET) $(CONF)

# Debug with gdb: make debug CONF=config.json
debug: $(TARGET)
	@if [ -z "$(CONF)" ]; then echo "Usage: make debug CONF=<config.json>" >&2; exit 1; fi
	@if [ ! -f "$(CONF)" ]; then echo "Config file not found: $(CONF)" >&2; exit 1; fi
	gdb ./$(TARGET) $(CONF)

# Smoke test (requires a built binary; tests/smoke_test.py builds synthetic TS)
test: $(TARGET)
	$(PYTHON) tests/smoke_test.py ./$(TARGET)

# Phony targets
.PHONY: all clean run debug test
