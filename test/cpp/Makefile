# Standalone unit tests for helpers that do not depend on DuckDB.
#   make -C test/cpp
CXX ?= c++
ROOT := ../..
OUT := $(ROOT)/build/unit

BUILD := $(ROOT)/build/release

.PHONY: test upload oauth cache read clean
test: $(OUT)/test_http_util $(OUT)/test_loopback $(OUT)/test_retry $(OUT)/test_metrics $(OUT)/test_glob \
		$(OUT)/test_sftp_util $(OUT)/test_sftp_pool $(OUT)/test_cache_metrics \
		$(OUT)/test_provider_error
	$(OUT)/test_http_util
	$(OUT)/test_loopback
	$(OUT)/test_retry
	$(OUT)/test_metrics
	$(OUT)/test_glob
	$(OUT)/test_sftp_util
	$(OUT)/test_sftp_pool
	$(OUT)/test_cache_metrics
	$(OUT)/test_provider_error

# cloud_http.cpp parses JSON with the yyjson copy vendored by DuckDB, which
# includes a few header-only DuckDB helpers.
YYJSON := $(ROOT)/duckdb/third_party/yyjson

# cloud_http.cpp, the metrics collector it reports to, and the provider error
# messages it uses for failed range reads.
HTTP_SRC := $(ROOT)/src/core/cloud_http.cpp $(ROOT)/src/core/cloud_metrics.cpp \
	$(ROOT)/src/core/provider_error.cpp
HTTP_DEPS := $(HTTP_SRC) $(ROOT)/src/include/core/cloud_http.hpp \
	$(ROOT)/src/include/core/cloud_metrics.hpp $(ROOT)/src/include/core/provider_error.hpp

$(OUT)/test_http_util: test_http_util.cpp $(HTTP_DEPS)
	@mkdir -p $(OUT)
	$(CXX) -std=c++17 -Wall -Wextra -I$(ROOT)/src/include -I$(YYJSON)/include \
		-I$(ROOT)/duckdb/src/include $< \
		$(HTTP_SRC) $(YYJSON)/yyjson.cpp -lcurl -o $@

$(OUT)/test_loopback: test_loopback.cpp $(ROOT)/src/core/cloud_loopback.cpp $(ROOT)/src/include/core/cloud_loopback.hpp
	@mkdir -p $(OUT)
	$(CXX) -std=c++17 -Wall -Wextra -I$(ROOT)/src/include $< \
		$(ROOT)/src/core/cloud_loopback.cpp -pthread -o $@

$(OUT)/test_retry: test_retry.cpp scripted_server.hpp $(HTTP_DEPS)
	@mkdir -p $(OUT)
	$(CXX) -std=c++17 -Wall -Wextra -I$(ROOT)/src/include -I$(YYJSON)/include \
		-I$(ROOT)/duckdb/src/include $< \
		$(HTTP_SRC) $(YYJSON)/yyjson.cpp -lcurl -pthread -o $@

$(OUT)/test_provider_error: test_provider_error.cpp scripted_server.hpp $(HTTP_DEPS)
	@mkdir -p $(OUT)
	$(CXX) -std=c++17 -Wall -Wextra -I$(ROOT)/src/include -I$(YYJSON)/include \
		-I$(ROOT)/duckdb/src/include $< \
		$(HTTP_SRC) $(YYJSON)/yyjson.cpp -lcurl -pthread -o $@

# -O2: the test prints the collector overhead per call, which only means
# something for optimised code, as in the release build.
$(OUT)/test_metrics: test_metrics.cpp scripted_server.hpp $(HTTP_DEPS)
	@mkdir -p $(OUT)
	$(CXX) -std=c++17 -O2 -Wall -Wextra -I$(ROOT)/src/include -I$(YYJSON)/include \
		-I$(ROOT)/duckdb/src/include $< \
		$(HTTP_SRC) $(YYJSON)/yyjson.cpp -lcurl -pthread -o $@

# CloudCache and the collector it reports to (#70); no network, no DuckDB.
CACHE_SRC := $(ROOT)/src/core/cloud_cache.cpp $(ROOT)/src/core/cloud_metrics.cpp
$(OUT)/test_cache_metrics: test_cache_metrics.cpp $(CACHE_SRC) \
		$(ROOT)/src/include/core/cloud_cache.hpp $(ROOT)/src/include/core/cloud_metrics.hpp
	@mkdir -p $(OUT)
	$(CXX) -std=c++17 -Wall -Wextra -I$(ROOT)/src/include $< $(CACHE_SRC) -pthread -o $@

$(OUT)/test_glob: test_glob.cpp $(ROOT)/src/core/cloud_glob.cpp $(ROOT)/src/include/core/cloud_glob.hpp
	@mkdir -p $(OUT)
	$(CXX) -std=c++17 -Wall -Wextra -I$(ROOT)/src/include $< \
		$(ROOT)/src/core/cloud_glob.cpp -o $@

$(OUT)/test_sftp_util: test_sftp_util.cpp $(ROOT)/src/include/providers/sftp_util.hpp
	@mkdir -p $(OUT)
	$(CXX) -std=c++17 -Wall -Wextra -I$(ROOT)/src/include $< -o $@

$(OUT)/test_sftp_pool: test_sftp_pool.cpp $(ROOT)/src/include/providers/sftp_pool.hpp
	@mkdir -p $(OUT)
	$(CXX) -std=c++17 -Wall -Wextra -I$(ROOT)/src/include $< -pthread -o $@

# The tests below need a finished release build: they link the static
# extension and libduckdb.
LINK_EXT := $(BUILD)/extension/cloudfs/libcloudfs_extension.a -L$(BUILD)/src -lduckdb \
	-lcurl -lssh2 -lssl -lcrypto -lz -Wl,-rpath,$(abspath $(BUILD)/src)
EXT_INCLUDES := -I$(ROOT)/duckdb/src/include -I$(ROOT)/src/include

upload: $(OUT)/test_upload
	$(OUT)/test_upload

cache: $(OUT)/test_cache_identity $(OUT)/test_cache_listing
	$(OUT)/test_cache_identity
	$(OUT)/test_cache_listing

read: $(OUT)/test_read_retry
	$(OUT)/test_read_retry

oauth: $(OUT)/test_oauth_persistence $(OUT)/test_gdrive_oauth $(OUT)/test_oauth_forms \
		$(OUT)/test_oauth_refresh
	$(OUT)/test_oauth_persistence
	$(OUT)/test_gdrive_oauth
	$(OUT)/test_oauth_forms
	$(OUT)/test_oauth_refresh

# Stand-in token endpoint shared by the OAuth request tests.
$(OUT)/test_oauth_forms $(OUT)/test_oauth_refresh: oauth_spy.hpp

$(OUT)/test_%: test_%.cpp $(BUILD)/extension/cloudfs/libcloudfs_extension.a
	@mkdir -p $(OUT)
	$(CXX) -std=c++17 $(EXT_INCLUDES) $< $(LINK_EXT) -pthread -o $@

clean:
	rm -rf $(OUT)
