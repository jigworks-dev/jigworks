cmake_minimum_required(VERSION 3.20.0)
find_package(Zephyr REQUIRED HINTS $ENV{ZEPHYR_BASE})
project(checksum_test)

target_sources(app PRIVATE src/main.c ../../../app/src/checksum.c)
target_include_directories(app PRIVATE ../../../app/src)
