#include <string.h>

#include "checksum.h"
#include "unity.h"

TEST_CASE("crc of the standard check string", "[checksum]")
{
    const char *check = "123456789";
    TEST_ASSERT_EQUAL_HEX16(0x29B1, crc16_ccitt((const uint8_t *)check, strlen(check)));
}

TEST_CASE("crc of nothing is the initial value", "[checksum]")
{
    TEST_ASSERT_EQUAL_HEX16(0xFFFF, crc16_ccitt(NULL, 0));
}

TEST_CASE("crc changes with one bit", "[checksum]")
{
    const uint8_t a[] = {0x00}, b[] = {0x01};
    TEST_ASSERT_NOT_EQUAL(crc16_ccitt(a, 1), crc16_ccitt(b, 1));
}
