# Unity test app for the demo's components (ESP-IDF's unit test layout).
cmake_minimum_required(VERSION 3.22)
set(EXTRA_COMPONENT_DIRS "../components")
include($ENV{IDF_PATH}/tools/cmake/project.cmake)
idf_build_set_property(MINIMAL_BUILD ON)
project(esp_idf_demo_test)
