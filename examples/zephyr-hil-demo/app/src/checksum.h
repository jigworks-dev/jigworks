#ifndef DEMO_CHECKSUM_H_
#define DEMO_CHECKSUM_H_

#include <stddef.h>
#include <stdint.h>

/* CRC-16/CCITT-FALSE: poly 0x1021, init 0xFFFF. */
uint16_t demo_crc16(const uint8_t *data, size_t len);

#endif
