#include <zephyr/kernel.h>
#include <zephyr/sys/printk.h>

#define TICK_MS 500

int main(void)
{
	printk("ticker on %s: every %d ms\n", CONFIG_BOARD_TARGET, TICK_MS);
	for (int n = 0;; n++) {
		printk("tick %d\n", n);
		k_msleep(TICK_MS);
	}
	return 0;
}
