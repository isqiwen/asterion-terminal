add_library(asterion_trading_session STATIC
  live_session.cpp
  account_reports.cpp
  account_loop.cpp
  account_journal.cpp
  account_policy.cpp
  account_records.cpp
  settings.cpp
  strategy_host.cpp
  strategy_validation.cpp
  strategy_local_bars.cpp
  dominant_series.cpp
  strategy_bars.cpp
  strategy_orders.cpp
  strategy_execution.cpp
)
target_include_directories(asterion_trading_session PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
target_link_libraries(asterion_trading_session PUBLIC Asterion::Futures asterion_sqlite asterion_protocol asterion_ctp_trader asterion_ctp asterion_observability)
add_executable(asterion_trading main.cpp)
target_link_libraries(asterion_trading PRIVATE asterion_trading_session asterion_protocol CLI11::CLI11)
asterion_target_defaults(asterion_trading_session)
asterion_target_defaults(asterion_trading)

add_subdirectory(ctp)

# The release for a trading host: one self-extracting script, setup.sh with
# the installation (bin/ lib/ runtime/ config/) appended as a tar.gz after a line
# "__ARCHIVE__". Built only when asked for: cmake --build … --target asterion_trading_setup
asterion_setup_script(asterion_trading_setup_script)
if(CMAKE_SYSTEM_NAME STREQUAL "Linux")
  add_dependencies(asterion_trading asterion_crash_reporter)
  set(runtime ${CMAKE_CURRENT_BINARY_DIR}/runtime/python)
  set(runtime_ready ${CMAKE_CURRENT_BINARY_DIR}/runtime/prepared.stamp)
  add_custom_command(OUTPUT ${runtime_ready}
    BYPRODUCTS ${runtime}/bin/python3
    COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/scripts/prepare_runtime.py ${runtime}
    COMMAND ${CMAKE_COMMAND} -E touch ${runtime_ready}
    DEPENDS ${CMAKE_CURRENT_SOURCE_DIR}/scripts/prepare_runtime.py
      ${CMAKE_CURRENT_SOURCE_DIR}/pyproject.toml ${CMAKE_CURRENT_SOURCE_DIR}/uv.lock
    VERBATIM)
  set(stage ${CMAKE_CURRENT_BINARY_DIR}/setup)
  set(release ${CMAKE_BINARY_DIR}/Asterion-Trading-${PROJECT_VERSION}-linux-x86_64.sh)
  set(layout ${stage}/asterion-trading)
  set(asterion_strategy_sources
    ${PROJECT_SOURCE_DIR}/apps/services/common/python/asterion_strategy/__init__.py
    ${PROJECT_SOURCE_DIR}/apps/services/common/python/asterion_strategy/combined.py
    ${PROJECT_SOURCE_DIR}/apps/services/common/python/asterion_strategy/core.py
    ${PROJECT_SOURCE_DIR}/apps/services/common/python/asterion_strategy/cross_section.py
    ${PROJECT_SOURCE_DIR}/apps/services/common/python/asterion_strategy/learning.py
    ${PROJECT_SOURCE_DIR}/apps/services/common/python/asterion_strategy/operators.py
    ${PROJECT_SOURCE_DIR}/apps/services/common/python/asterion_strategy/portfolio.py)
  set(asterion_operators_copy)
  set(asterion_operators_dep)
  if(TARGET asterion_operators)
    set(asterion_operators_copy COMMAND ${CMAKE_COMMAND} -E copy $<TARGET_FILE:asterion_operators> ${layout}/lib/strategy/)
    set(asterion_operators_dep asterion_operators)
  endif()
  add_custom_command(OUTPUT ${release}
    COMMAND ${CMAKE_COMMAND} -E rm -rf ${stage}
    COMMAND ${CMAKE_COMMAND} -E make_directory ${layout}/bin ${layout}/lib ${layout}/config
    COMMAND ${CMAKE_COMMAND} -E copy $<TARGET_FILE:asterion_crash_reporter> ${layout}/bin/
    COMMAND ${CMAKE_COMMAND} -E copy ${CMAKE_CURRENT_SOURCE_DIR}/config/logging.json ${layout}/config/
    COMMAND ${CMAKE_COMMAND} -E copy $<TARGET_FILE:asterion_trading> ${CMAKE_CURRENT_BINARY_DIR}/setup.sh ${PROJECT_SOURCE_DIR}/scripts/services/cold_backup.py ${layout}/bin/
    COMMAND ${CMAKE_COMMAND} -E copy ${CMAKE_BINARY_DIR}/ctp-trader.so ${CMAKE_BINARY_DIR}/ctp-md.so ${layout}/lib/
    COMMAND ${CMAKE_COMMAND} -E make_directory ${layout}/lib/strategy/asterion ${layout}/lib/strategy/asterion_strategy
    COMMAND ${CMAKE_COMMAND} -E copy ${CMAKE_CURRENT_SOURCE_DIR}/python/strategy_runner.py ${layout}/lib/strategy/
    ${asterion_operators_copy}
    COMMAND ${CMAKE_COMMAND} -E copy ${asterion_strategy_sources} ${layout}/lib/strategy/asterion_strategy/
    COMMAND ${CMAKE_COMMAND} -E copy ${CMAKE_BINARY_DIR}/generated-python/asterion/strategy_pb2.py ${CMAKE_BINARY_DIR}/generated-python/asterion/common_pb2.py ${layout}/lib/strategy/asterion/
    COMMAND ${CMAKE_COMMAND} -E copy_directory ${runtime} ${layout}/runtime/python
    COMMAND ${CMAKE_COMMAND} -DSOURCE=${PROJECT_SOURCE_DIR}/build/ctp-sdk/linux-x86_64/provenance.json
      -DDESTINATION=${layout}/lib -P ${PROJECT_SOURCE_DIR}/cmake/StageCtpProvenance.cmake
    COMMAND ${CMAKE_COMMAND} -E chdir ${stage} ${CMAKE_COMMAND} -E tar czf payload.tar.gz asterion-trading
    COMMAND sh -c "{ cat \"$1\"; echo __ARCHIVE__; cat \"$2\"; } > \"$3\" && chmod 755 \"$3\"" setup
      ${CMAKE_CURRENT_BINARY_DIR}/setup.sh ${stage}/payload.tar.gz ${release}
    DEPENDS asterion_trading_setup_script asterion_crash_reporter ${CMAKE_CURRENT_SOURCE_DIR}/config/logging.json asterion_trading asterion_python_protocol ${CMAKE_CURRENT_BINARY_DIR}/setup.sh
      ${PROJECT_SOURCE_DIR}/scripts/services/cold_backup.py
      ${PROJECT_SOURCE_DIR}/build/ctp-sdk/linux-x86_64/provenance.json ${PROJECT_SOURCE_DIR}/cmake/StageCtpProvenance.cmake
      ${runtime_ready} ${runtime}/bin/python3
      ${CMAKE_CURRENT_SOURCE_DIR}/python/strategy_runner.py ${asterion_strategy_sources}
      ${asterion_operators_dep}
      ${CMAKE_BINARY_DIR}/generated-python/asterion/strategy_pb2.py
      ${CMAKE_BINARY_DIR}/ctp-trader.so
      ${CMAKE_BINARY_DIR}/ctp-md.so
    VERBATIM)
  add_custom_target(asterion_trading_setup DEPENDS ${release})
endif()
