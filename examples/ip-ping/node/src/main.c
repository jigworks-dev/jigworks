/*
 * A node for Jigworks topology tests: Zephyr networking and its shell, nothing else.
 * Jigworks gives each node its TAP, MAC and IPv4 address on the command line.
 *
 * SPDX-License-Identifier: Apache-2.0
 */
#include <zephyr/kernel.h>

int main(void)
{
	printk("ipnode ready\n");
	return 0;
}
