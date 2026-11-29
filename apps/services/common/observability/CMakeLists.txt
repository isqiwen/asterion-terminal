add_library(asterion_observability STATIC
  alert_webhook.cpp
  systemd_watchdog.cpp
)
target_include_directories(asterion_observability PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
target_link_libraries(asterion_observability PUBLIC Asterion::System PRIVATE httplib::httplib)
asterion_target_defaults(asterion_observability)
