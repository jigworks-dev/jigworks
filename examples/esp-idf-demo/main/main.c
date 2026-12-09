/* Jigworks ESP-IDF demo: a line-based console that answers `crc <text>` with the text's
 * CRC-16/CCITT-FALSE, so a hardware test can check it against the host's. */

#include <stdio.h>
#include <string.h>

#include "checksum.h"
#include "driver/uart.h"
#include "driver/uart_vfs.h"
#include "esp_app_desc.h"
#include "sdkconfig.h"

void app_main(void)
{
    /* Blocking line input on the console UART (stdin is non-blocking without the driver). */
    uart_driver_install(CONFIG_ESP_CONSOLE_UART_NUM, 256, 0, 0, NULL, 0);
    uart_vfs_dev_use_driver(CONFIG_ESP_CONSOLE_UART_NUM);
    uart_vfs_dev_port_set_rx_line_endings(CONFIG_ESP_CONSOLE_UART_NUM, ESP_LINE_ENDINGS_CR);
    setvbuf(stdin, NULL, _IONBF, 0);

    printf("demo %s ready\n", esp_app_get_description()->version);
    char line[128];
    while (true) {
        printf("demo> ");
        fflush(stdout);
        if (fgets(line, sizeof(line), stdin) == NULL) {
            continue;
        }
        line[strcspn(line, "\r\n")] = '\0';
        if (strncmp(line, "crc ", 4) == 0) {
            const char *text = line + 4;
            printf("crc 0x%04X\n", crc16_ccitt((const uint8_t *)text, strlen(text)));
        } else if (line[0] != '\0') {
            printf("unknown command: %s\n", line);
        }
    }
}
