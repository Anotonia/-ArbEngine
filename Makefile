CXX ?= c++
PYTHON ?= python3
PKG_CONFIG ?= pkg-config
BUILD_DIR ?= build
CXXFLAGS ?= -O3 -g

CURL_CRYPTO_MODULES := 'libcurl >= 7.85' 'libcrypto >= 1.1'
CURL_CRYPTO_CFLAGS := $(shell $(PKG_CONFIG) --cflags $(CURL_CRYPTO_MODULES) 2>/dev/null)
CURL_CRYPTO_LIBS := $(shell $(PKG_CONFIG) --libs $(CURL_CRYPTO_MODULES) 2>/dev/null)
JSONCPP_CFLAGS ?= $(shell $(PKG_CONFIG) --cflags 'jsoncpp >= 1.9.4' 2>/dev/null)
JSONCPP_LIBS ?= $(shell $(PKG_CONFIG) --libs 'jsoncpp >= 1.9.4' 2>/dev/null)

# The research workspace has JsonCpp 1.9.6 headers in Slicer and the matching system SONAME.
ifeq ($(strip $(JSONCPP_LIBS)),)
SLICER_JSONCPP_HEADERS := /opt/slicer/5.12.4/include
SYSTEM_JSONCPP := $(shell $(CXX) -print-file-name=libjsoncpp.so.26)
ifneq ($(and $(wildcard $(SLICER_JSONCPP_HEADERS)/json/json.h),$(wildcard $(SYSTEM_JSONCPP))),)
JSONCPP_CFLAGS := -isystem $(SLICER_JSONCPP_HEADERS)
JSONCPP_LIBS := $(SYSTEM_JSONCPP)
endif
endif

ENGINE_SOURCES := src/main.cpp src/rpc.cpp src/shadow_capture.cpp src/shadow_runtime.cpp src/shadow_execution.cpp src/shadow_stress.cpp src/survival.cpp src/ws_heads.cpp
ENGINE_OBJECTS := $(ENGINE_SOURCES:%.cpp=$(BUILD_DIR)/%.o)
CORE_OBJECT := $(BUILD_DIR)/src/amount.o
TEST_OBJECT := $(BUILD_DIR)/tests/test.o
EXECUTION_TEST_OBJECT := $(BUILD_DIR)/tests/test_shadow_execution.o
QUANT_TEST_OBJECT := $(BUILD_DIR)/tests/test_quant.o

.PHONY: all check check-deps evidence
all: $(BUILD_DIR)/arbengine $(BUILD_DIR)/arb_tests $(BUILD_DIR)/shadow_execution_tests $(BUILD_DIR)/quant_tests

check-deps:
	@$(PKG_CONFIG) --exists $(CURL_CRYPTO_MODULES) || (echo 'Install pkg-config, libcurl >= 7.85 and OpenSSL >= 1.1 development packages' >&2; exit 1)
	@test -n '$(JSONCPP_LIBS)' || (echo 'Install the JsonCpp development package or set JSONCPP_CFLAGS and JSONCPP_LIBS' >&2; exit 1)

$(BUILD_DIR)/%.o: %.cpp | check-deps
	@mkdir -p $(dir $@)
	$(CXX) -Isrc $(CURL_CRYPTO_CFLAGS) $(JSONCPP_CFLAGS) $(CPPFLAGS) -std=c++20 -Wall -Wextra $(CXXFLAGS) -MMD -MP -c $< -o $@

$(BUILD_DIR)/arbengine: $(ENGINE_OBJECTS) $(CORE_OBJECT)
	$(CXX) $(LDFLAGS) $^ $(CURL_CRYPTO_LIBS) $(JSONCPP_LIBS) $(LDLIBS) -o $@

$(BUILD_DIR)/arb_tests: $(TEST_OBJECT) $(CORE_OBJECT)
	$(CXX) $(LDFLAGS) $^ $(CURL_CRYPTO_LIBS) $(LDLIBS) -o $@

$(BUILD_DIR)/shadow_execution_tests: $(EXECUTION_TEST_OBJECT) $(BUILD_DIR)/src/shadow_execution.o $(CORE_OBJECT)
	$(CXX) $(LDFLAGS) $^ $(CURL_CRYPTO_LIBS) $(LDLIBS) -o $@

$(BUILD_DIR)/quant_tests: $(QUANT_TEST_OBJECT) $(CORE_OBJECT)
	$(CXX) $(LDFLAGS) $^ $(CURL_CRYPTO_LIBS) $(LDLIBS) -o $@

check: all
	$(BUILD_DIR)/arb_tests
	$(BUILD_DIR)/shadow_execution_tests
	$(BUILD_DIR)/quant_tests
	$(PYTHON) tests/test_quote_reference.py $(BUILD_DIR)/arb_tests
	$(PYTHON) tests/test_live.py $(BUILD_DIR)/arbengine
	$(PYTHON) tests/test_recovery.py $(BUILD_DIR)/arbengine
	$(PYTHON) tests/test_evolution.py
	$(PYTHON) tests/test_compare_policies.py
	$(PYTHON) tests/test_survival.py $(BUILD_DIR)/arbengine
	$(PYTHON) tests/test_stress_batch.py $(BUILD_DIR)/arbengine
	$(PYTHON) tests/test_strategy_batch.py $(BUILD_DIR)/arbengine
	$(PYTHON) tests/test_evolution_loop.py $(BUILD_DIR)/arbengine
	$(PYTHON) tests/test_shadow_evolution.py $(BUILD_DIR)/arbengine
	$(PYTHON) tests/test_shadow_evolution_worker.py
	$(PYTHON) tests/test_workbench.py $(BUILD_DIR)/arbengine

evidence: check
	CXX='$(CXX)' bash tools/record_benchmarks.sh $(BUILD_DIR)/arbengine $(BUILD_DIR)/evidence
	$(PYTHON) tests/run_fixture.py $(BUILD_DIR)/arbengine "$$(mktemp -d $(BUILD_DIR)/evidence/fixture-XXXXXX)"

-include $(ENGINE_OBJECTS:.o=.d) $(CORE_OBJECT:.o=.d) $(TEST_OBJECT:.o=.d) $(EXECUTION_TEST_OBJECT:.o=.d) $(QUANT_TEST_OBJECT:.o=.d)
