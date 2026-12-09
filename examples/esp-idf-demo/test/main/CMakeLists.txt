# WHOLE_ARCHIVE: TEST_CASEs register themselves from constructors, which the linker would drop
idf_component_register(SRCS "test_main.c" "test_checksum.c" REQUIRES unity checksum WHOLE_ARCHIVE)
