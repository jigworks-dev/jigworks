/*
 * Jigworks HIL demo app.
 *
 * Prints "app ready" after boot and offers shell commands the HIL tests drive:
 *   ping            -> "pong"           (round-trip timing test)
 *   crc <text>      -> "crc 0xXXXX"     (functional check)
 *   loopback        -> "loopback ok" / "loopback fail" (GPIO out -> in, jumper wired on the bench)
 *   idle <s>        -> "idle <s>s", then <s> seconds with the console suspended, then "awake"
 *                      (the power test measures the current meanwhile)
 *   button_echo on|off -> "button_echo on|off": button 1 (sw0) lights LED 1 (led0) from its
 *                      interrupt; the response test presses the button from the bench host and
 *                      times the LED. Off at boot: the interrupt costs idle current.
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <zephyr/kernel.h>
#include <zephyr/shell/shell.h>
#include <zephyr/drivers/gpio.h>
#include <zephyr/pm/device.h>

#include "checksum.h"

#define LOOP_NODE DT_PATH(zephyr_user)

#if DT_NODE_HAS_PROP(LOOP_NODE, loopback_out_gpios) && DT_NODE_HAS_PROP(LOOP_NODE, loopback_in_gpios)
#define HAVE_LOOPBACK 1
static const struct gpio_dt_spec loop_out = GPIO_DT_SPEC_GET(LOOP_NODE, loopback_out_gpios);
static const struct gpio_dt_spec loop_in = GPIO_DT_SPEC_GET(LOOP_NODE, loopback_in_gpios);
#else
#define HAVE_LOOPBACK 0
#endif

#if DT_NODE_EXISTS(DT_ALIAS(sw0)) && DT_NODE_EXISTS(DT_ALIAS(led0))
#define HAVE_BUTTON_ECHO 1
static const struct gpio_dt_spec echo_button = GPIO_DT_SPEC_GET(DT_ALIAS(sw0), gpios);
static const struct gpio_dt_spec echo_led = GPIO_DT_SPEC_GET(DT_ALIAS(led0), gpios);
static struct gpio_callback echo_cb;

static void button_changed(const struct device *port, struct gpio_callback *cb, uint32_t pins)
{
	ARG_UNUSED(port);
	ARG_UNUSED(cb);
	ARG_UNUSED(pins);
	gpio_pin_set_dt(&echo_led, gpio_pin_get_dt(&echo_button));
}
#else
#define HAVE_BUTTON_ECHO 0
#endif

static int cmd_ping(const struct shell *sh, size_t argc, char **argv)
{
	ARG_UNUSED(argc);
	ARG_UNUSED(argv);
	shell_print(sh, "pong");
	return 0;
}

static int cmd_crc(const struct shell *sh, size_t argc, char **argv)
{
	if (argc < 2) {
		shell_error(sh, "usage: crc <text>");
		return -EINVAL;
	}
	shell_print(sh, "crc 0x%04X", demo_crc16((const uint8_t *)argv[1], strlen(argv[1])));
	return 0;
}

static int cmd_loopback(const struct shell *sh, size_t argc, char **argv)
{
	ARG_UNUSED(argc);
	ARG_UNUSED(argv);
#if HAVE_LOOPBACK
	if (!gpio_is_ready_dt(&loop_out) || !gpio_is_ready_dt(&loop_in)) {
		shell_print(sh, "loopback fail: gpio not ready");
		return -ENODEV;
	}
	gpio_pin_configure_dt(&loop_out, GPIO_OUTPUT_INACTIVE);
	gpio_pin_configure_dt(&loop_in, GPIO_INPUT);
	for (int level = 0; level < 2; level++) {
		gpio_pin_set_dt(&loop_out, level);
		k_busy_wait(100);
		if (gpio_pin_get_dt(&loop_in) != level) {
			shell_print(sh, "loopback fail: wrote %d read %d", level, !level);
			return -EIO;
		}
	}
	shell_print(sh, "loopback ok");
	return 0;
#else
	shell_print(sh, "loopback unsupported");
	return -ENOTSUP;
#endif
}

static int cmd_idle(const struct shell *sh, size_t argc, char **argv)
{
	int seconds = argc > 1 ? atoi(argv[1]) : 5;

	if (seconds < 1 || seconds > 60) {
		shell_error(sh, "usage: idle <1..60 seconds>");
		return -EINVAL;
	}
	shell_print(sh, "idle %ds", seconds);
#if defined(CONFIG_DEMO_IDLE_SUSPEND_CONSOLE)
	const struct device *uart = DEVICE_DT_GET(DT_CHOSEN(zephyr_shell_uart));

	k_sleep(K_MSEC(50)); /* let the reply leave before the UART stops */
	(void)pm_device_action_run(uart, PM_DEVICE_ACTION_SUSPEND); /* -ENOTSUP: stays on */
	k_sleep(K_SECONDS(seconds));
	(void)pm_device_action_run(uart, PM_DEVICE_ACTION_RESUME);
#else
	k_sleep(K_SECONDS(seconds));
#endif
	shell_print(sh, "awake");
	return 0;
}

static int cmd_button_echo(const struct shell *sh, size_t argc, char **argv)
{
	bool on = argc > 1 && strcmp(argv[1], "on") == 0;

	if (argc < 2 || (!on && strcmp(argv[1], "off") != 0)) {
		shell_error(sh, "usage: button_echo on|off");
		return -EINVAL;
	}
#if HAVE_BUTTON_ECHO
	static bool added;

	if (!gpio_is_ready_dt(&echo_button) || !gpio_is_ready_dt(&echo_led)) {
		shell_print(sh, "button_echo fail: gpio not ready");
		return -ENODEV;
	}
	gpio_pin_configure_dt(&echo_led, GPIO_OUTPUT_INACTIVE);
	gpio_pin_configure_dt(&echo_button, GPIO_INPUT);
	if (!added) {
		gpio_init_callback(&echo_cb, button_changed, BIT(echo_button.pin));
		gpio_add_callback(echo_button.port, &echo_cb);
		added = true;
	}
	gpio_pin_interrupt_configure_dt(&echo_button,
					on ? GPIO_INT_EDGE_BOTH : GPIO_INT_DISABLE);
	shell_print(sh, "button_echo %s", on ? "on" : "off");
	return 0;
#else
	shell_print(sh, "button_echo unsupported");
	return -ENOTSUP;
#endif
}

SHELL_CMD_REGISTER(ping, NULL, "Reply pong", cmd_ping);
SHELL_CMD_REGISTER(button_echo, NULL, "Button 1 lights LED 1: on|off", cmd_button_echo);
SHELL_CMD_REGISTER(idle, NULL, "Idle for <s> seconds with the console suspended", cmd_idle);
SHELL_CMD_REGISTER(crc, NULL, "CRC-16/CCITT-FALSE of a string", cmd_crc);
SHELL_CMD_REGISTER(loopback, NULL, "GPIO loopback self-test", cmd_loopback);

int main(void)
{
	printf("app ready\n");
	return 0;
}
