#include <string.h>
#include <zephyr/ztest.h>

#include "checksum.h"

ZTEST(checksum, test_known_vector)
{
	/* CRC-16/CCITT-FALSE check value */
	zassert_equal(demo_crc16((const uint8_t *)"123456789", 9), 0x29B1);
}

ZTEST(checksum, test_empty)
{
	zassert_equal(demo_crc16(NULL, 0), 0xFFFF);
}

ZTEST_SUITE(checksum, NULL, NULL, NULL, NULL, NULL);
